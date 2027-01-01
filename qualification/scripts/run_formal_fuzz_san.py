"""Run the formal_fuzz_san qualification suite and emit results.jsonl."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import ledger

SUITE = "formal_fuzz_san"
VIOLATION = "oracle_or_miri_ub_defect_caught"
FUZZ_TARGETS = (
    "fuzz_host_parsers",
    "fuzz_cpuid_policy",
    "fuzz_fast_divisor",
    "fuzz_bit_algebra",
    "fuzz_pool_text",
)
MIRI_PACKAGE_ARGS = {
    "uarch-core": ("-p", "uarch-core", "--lib", "--tests"),
    "uarch-arch": ("-p", "uarch-arch", "--lib", "--tests"),
    "uarch-detect": ("-p", "uarch-detect", "--test", "detect_scenario"),
}
CRASH_PATTERNS = (
    "ERROR: libFuzzer:",
    "SUMMARY: AddressSanitizer:",
    "ERROR: AddressSanitizer:",
    "panicked at",
    "fatal runtime error:",
    "Deadly signal",
)
SAN_PATTERNS = (
    "ERROR: AddressSanitizer:",
    "SUMMARY: AddressSanitizer:",
    "ERROR: LeakSanitizer:",
    "WARNING: ThreadSanitizer:",
    "SUMMARY: ThreadSanitizer:",
)
TSAN_PATTERNS = (
    "WARNING: ThreadSanitizer:",
    "SUMMARY: ThreadSanitizer:",
    "data race",
)


def _run_cmd(argv, *, cwd=None, env=None, timeout=600):
    return subprocess.run(
        [str(part) for part in argv],
        cwd=cwd,
        env=env if env is not None else ledger.clean_env({"LC_ALL": "C"}),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def parse_driver_json(stdout):
    """Parse the final JSON object emitted on stdout by a driver or harness."""
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            data = json.loads(stripped)
            if isinstance(data, dict):
                return data
    raise ValueError("process produced no JSON object on stdout")


def parse_libfuzzer_output(text, returncode, artifact_dir=None):
    """Extract executed runs, fuzzing seconds, and crash count from libFuzzer logs."""
    runs = 0
    seconds = 0
    done_match = None
    for match in re.finditer(r"Done\s+(\d+)\s+runs\s+in\s+(\d+)\s+second", text):
        done_match = match
    if done_match is not None:
        runs = int(done_match.group(1))
        seconds = int(done_match.group(2))
    else:
        for match in re.finditer(r"#(\d+)\s+DONE\b", text):
            runs = max(runs, int(match.group(1)))
        for match in re.finditer(r"stat::number_of_executed_units:\s*(\d+)", text):
            runs = max(runs, int(match.group(1)))

    crashes = sum(text.count(token) for token in CRASH_PATTERNS)
    if artifact_dir is not None and Path(artifact_dir).is_dir():
        artifacts = [p for p in Path(artifact_dir).iterdir() if p.is_file()]
        crashes += len(artifacts)
    if returncode != 0 and crashes == 0:
        crashes = 1
    return {"runs": runs, "seconds": seconds, "crashes": crashes}


def parse_cargo_test_output(text, returncode):
    """Summarize Rust libtest output plus Miri UB and sanitizer diagnostic counts."""
    passed = 0
    failed = 0
    ignored = 0
    for match in re.finditer(
        r"test result:\s*(?:ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;\s*(\d+)\s+ignored;",
        text,
    ):
        passed += int(match.group(1))
        failed += int(match.group(2))
        ignored += int(match.group(3))
    ub_reports = len(re.findall(r"Undefined Behavior", text, re.IGNORECASE))
    sanitizer_reports = sum(text.count(token) for token in SAN_PATTERNS)
    return {
        "passed": passed,
        "failed": failed,
        "ignored": ignored,
        "ub_reports": ub_reports,
        "sanitizer_reports": sanitizer_reports,
        "ok": returncode == 0,
    }


def parse_tsan_output(stdout, stderr, returncode):
    """Parse TSan harness JSON summary and count ThreadSanitizer data race reports."""
    combined = stdout + "\n" + stderr
    data_races = sum(combined.count(token) for token in TSAN_PATTERNS)
    try:
        payload = parse_driver_json(stdout)
    except ValueError:
        payload = {}
        data_races = max(data_races, 1)
    if returncode != 0 and data_races == 0:
        data_races = 1
    return {
        "threads": int(payload.get("threads", 0)),
        "entry_points": int(payload.get("entry_points", 0)),
        "data_races": data_races,
    }


def evaluate_oracle_gate(payload, returncode):
    """Return True only when an oracle_driver run completed cleanly with zero mismatches."""
    if returncode != 0 or not isinstance(payload, dict):
        return False
    return (
        int(payload.get("mismatches", 1)) == 0
        and int(payload.get("x86_tiers", 0)) == 4
        and int(payload.get("random_inputs", 0)) > 0
    )


def evaluate_miri_ub_caught(text, returncode):
    """Return True only when Miri rejected a UB mutant with an Undefined Behavior report."""
    return returncode != 0 and bool(re.search(r"Undefined Behavior", text, re.IGNORECASE))


def evaluate_neg_oracle_miri(baseline_ok, oracle_mutant_caught, miri_mutant_caught):
    """Combine baseline and mutant outcomes for the formal_fuzz_san negative control."""
    baseline_accepted = 1 if baseline_ok else 0
    mutants_rejected = int(bool(oracle_mutant_caught)) + int(bool(miri_mutant_caught))
    metrics = {
        "baseline_accepted": baseline_accepted,
        "mutants_rejected": mutants_rejected,
        "oracle_mutant_caught": int(bool(oracle_mutant_caught)),
        "miri_ub_mutant_caught": int(bool(miri_mutant_caught)),
    }
    if baseline_accepted == 1 and mutants_rejected >= 2:
        metrics["violation"] = VIOLATION
    else:
        metrics["violation"] = "oracle_or_miri_ub_defect_escaped"
    return metrics


def _write_tsan_harness(crate_dir, threads, iterations):
    src_dir = crate_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    arch_path = (ledger.REPOSITORY / "crates/uarch-arch").resolve().as_posix()
    detect_path = (ledger.REPOSITORY / "crates/uarch-detect").resolve().as_posix()
    ledger.write_text(
        crate_dir / "Cargo.toml",
        "\n".join([
            "[workspace]",
            "",
            "[package]",
            'name = "tsan-concurrency-harness"',
            'version = "0.1.0"',
            'edition = "2024"',
            "publish = false",
            "",
            "[dependencies]",
            f'uarch-arch = {{ path = "{arch_path}", default-features = false }}',
            f'uarch-detect = {{ path = "{detect_path}", default-features = false }}',
            "",
        ]),
    )
    main_rs = "\n".join([
        "use std::sync::atomic::{AtomicUsize, Ordering};",
        "use uarch_arch::{Arch, ArchVisitor};",
        "use uarch_detect::{",
        "    DetectPolicy, ExecutionDomainPolicy, HostHardwareAudit, UnknownPdep, WidePolicy,",
        "    detect, detect_with_evidence,",
        "};",
        "",
        "struct KernelProbe { val: u64, mask: u64 }",
        "impl ArchVisitor for KernelProbe {",
        "    type Output = u64;",
        "    fn visit<A: Arch>(self, arch: A) -> u64 {",
        "        let g = arch.bit_gather(self.val, self.mask);",
        "        let s = arch.bit_scatter(g, self.mask);",
        "        let keys = [1i64, 4, 9, 16];",
        "        let vals = [10i64, 20, 30, 40];",
        "        let sum = arch.masked_sum_lt_i64x4(&keys, &vals, 10) as u64;",
        "        let idx = u64::from(arch.find_first_ge_i64x4(&keys, 9).unwrap_or(99));",
        "        s ^ sum ^ idx",
        "    }",
        "}",
        "",
        "fn main() {",
        f"    const THREADS: usize = {threads};",
        f"    const ITERATIONS: usize = {iterations};",
        "    let ready = AtomicUsize::new(0);",
        "    let checks = AtomicUsize::new(0);",
        "    let policies = [",
        "        DetectPolicy::default(),",
        "        DetectPolicy {",
        "            wide: WidePolicy::Auto,",
        "            unknown_pdep: UnknownPdep::Conservative,",
        "            domain: ExecutionDomainPolicy::CommonSubset,",
        "        },",
        "        DetectPolicy {",
        "            wide: WidePolicy::Allow512,",
        "            unknown_pdep: UnknownPdep::AssumeFast,",
        "            domain: ExecutionDomainPolicy::CommonSubset,",
        "        },",
        "    ];",
        "    std::thread::scope(|scope| {",
        "        for tid in 0..THREADS {",
        "            let ready_ref = &ready;",
        "            let checks_ref = &checks;",
        "            let policies_ref = &policies;",
        "            scope.spawn(move || {",
        "                ready_ref.fetch_add(1, Ordering::AcqRel);",
        "                while ready_ref.load(Ordering::Acquire) < THREADS {",
        "                    std::hint::spin_loop();",
        "                }",
        "                let mut acc = 0u64;",
        "                for iter in 0..ITERATIONS {",
        "                    let pol = policies_ref[(tid + iter) % policies_ref.len()];",
        "                    let tier = detect(pol).ok();",
        "                    let outcome = detect_with_evidence(pol).ok();",
        "                    let report = HostHardwareAudit::probe();",
        "                    if let (Some(t), Some(o)) = (tier, outcome) {",
        "                        assert_eq!(t.id(), o.tier.id());",
        "                        let probe = KernelProbe {",
        "                            val: 0xdead_beef_0000_0000u64 ^ (iter as u64),",
        "                            mask: 0x5555_5555_5555_5555u64,",
        "                        };",
        "                        acc ^= t.dispatch(probe);",
        "                    }",
        "                    let _ = std::hint::black_box(report.invariant_tsc);",
        "                    checks_ref.fetch_add(1, Ordering::Relaxed);",
        "                }",
        "                std::hint::black_box(acc);",
        "            });",
        "        }",
        "    });",
        "    let total = checks.load(Ordering::Acquire);",
        "    println!(",
        '        "{{\\"threads\\":{},\\"entry_points\\":4,\\"iterations_per_thread\\":{},\\"checks\\":{}}}",',
        "        THREADS, ITERATIONS, total",
        "    );",
        "}",
        "",
    ])
    ledger.write_text(src_dir / "main.rs", main_rs)
    shutil.copy2(ledger.REPOSITORY / "Cargo.lock", crate_dir / "Cargo.lock")


def _write_miri_ub_mutant(crate_dir):
    src_dir = crate_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        crate_dir / "Cargo.toml",
        "\n".join([
            "[workspace]",
            "",
            "[package]",
            'name = "miri-ub-mutant"',
            'version = "0.1.0"',
            'edition = "2024"',
            "publish = false",
            "",
        ]),
    )
    ledger.write_text(
        src_dir / "lib.rs",
        "\n".join([
            "#[cfg(test)]",
            "mod tests {",
            "    #[test]",
            "    fn intentional_aliasing_ub() {",
            "        let mut value: u64 = 7;",
            "        let ptr: *mut u64 = &raw mut value;",
            "        // SAFETY: Intentional negative-control aliasing mutant for Miri.",
            "        let shared: &u64 = unsafe { &*ptr };",
            "        // SAFETY: Mutating through ptr invalidates shared under SB and TB.",
            "        unsafe {",
            "            *ptr = 42;",
            "        }",
            "        assert_eq!(*shared, 42);",
            "    }",
            "}",
            "",
        ]),
    )


class FormalSuiteRunner:
    """Stateful runner caching the built oracle_driver binary across cases."""

    def __init__(self):
        self._driver = None

    def _ensure_driver(self):
        if self._driver is None:
            bin_dir = ledger.build_driver("oracle_driver", profile="release", target_subdir="drivers")
            self._driver = bin_dir / "oracle_driver"
        return self._driver

    def case_oracle(self, ctx):
        driver = self._ensure_driver()
        inputs = 1_000_000 if ctx.mode == "quick" else 10_000_000
        done = _run_cmd([driver, "--inputs", str(inputs), "--seed", "0x9e3779b97f4a7c15"], timeout=300)
        ledger.write_text(ctx.out_dir / "oracle.log", done.stdout + done.stderr)
        payload = parse_driver_json(done.stdout)
        mismatches = int(payload.get("mismatches", 1))
        if done.returncode != 0:
            mismatches = max(mismatches, 1)
        return {
            "random_inputs": int(payload.get("random_inputs", 0)),
            "x86_tiers": int(payload.get("x86_tiers", 0)),
            "mismatches": mismatches,
        }

    def case_fuzz(self, target, ctx):
        fuzz_dir = ledger.ROOT / "fuzz"
        fuzz_target_dir = fuzz_dir / "target"
        src_corpus = fuzz_dir / "corpus" / target
        run_corpus = ctx.out_dir / f"corpus_{target}"
        artifact_dir = ctx.out_dir / f"artifacts_{target}"
        if run_corpus.exists():
            shutil.rmtree(run_corpus)
        shutil.copytree(src_corpus, run_corpus)
        if artifact_dir.exists():
            shutil.rmtree(artifact_dir)
        artifact_dir.mkdir(parents=True, exist_ok=True)

        rss_limit = int(ctx.parameters["fuzz_rss_limit_mb"])
        max_time = 10 if ctx.mode == "quick" else 65
        cmd = [
            "cargo",
            "+nightly",
            "fuzz",
            "run",
            "--fuzz-dir",
            str(fuzz_dir),
            "--target-dir",
            str(fuzz_target_dir),
            target,
            str(run_corpus),
            "--",
            f"-rss_limit_mb={rss_limit}",
            f"-max_total_time={max_time}",
            "-runs=-1",
            f"-artifact_prefix={artifact_dir}/",
        ]
        done = _run_cmd(
            cmd,
            cwd=ledger.ROOT,
            env=ledger.build_env(fuzz_target_dir, {"CARGO_NET_OFFLINE": "true"}),
            timeout=max_time + 300,
        )
        combined = done.stdout + "\n" + done.stderr
        ledger.write_text(ctx.out_dir / f"{target}.log", combined)
        # Remove empty auto-created fuzz/artifacts/<target> directory if cargo-fuzz created one.
        auto_art = fuzz_dir / "artifacts" / target
        if auto_art.is_dir() and not any(auto_art.iterdir()):
            auto_art.rmdir()
        auto_root = fuzz_dir / "artifacts"
        if auto_root.is_dir() and not any(auto_root.iterdir()):
            auto_root.rmdir()
        return parse_libfuzzer_output(combined, done.returncode, artifact_dir=artifact_dir)

    def case_miri(self, ctx):
        packages = list(ctx.parameters["miri_packages"])
        target_dir = ledger.ROOT / "target" / "miri"
        models = (("sb", ""), ("tb", "-Zmiri-tree-borrows"))
        passed_total = 0
        ub_reports = 0
        models_ok = 0
        pkg_models = {pkg: 0 for pkg in packages}

        for tag, flags in models:
            model_logs = []
            model_ok = True
            for pkg in packages:
                pkg_args = MIRI_PACKAGE_ARGS[pkg]
                cmd = [
                    "cargo",
                    "+nightly",
                    "miri",
                    "test",
                    "--manifest-path",
                    str(ledger.REPOSITORY / "Cargo.toml"),
                    "--locked",
                    "--target-dir",
                    str(target_dir),
                    *pkg_args,
                ]
                env = ledger.build_env(
                    target_dir,
                    {"CARGO_NET_OFFLINE": "true", "MIRIFLAGS": flags},
                )
                done = _run_cmd(cmd, cwd=ledger.REPOSITORY, env=env, timeout=600)
                combined = done.stdout + "\n" + done.stderr
                model_logs.append(f"=== {pkg} (rc={done.returncode}) ===\n{combined}\n")
                parsed = parse_cargo_test_output(combined, done.returncode)
                passed_total += parsed["passed"]
                ub_reports += parsed["ub_reports"]
                if parsed["ok"] and parsed["failed"] == 0 and parsed["ub_reports"] == 0 and parsed["passed"] > 0:
                    pkg_models[pkg] += 1
                else:
                    model_ok = False
            ledger.write_text(ctx.out_dir / f"miri_{tag}.log", "".join(model_logs))
            if model_ok:
                models_ok += 1

        covered_packages = sum(1 for count in pkg_models.values() if count == len(models))
        return {
            "borrowing_models": models_ok,
            "packages": covered_packages,
            "tests_passed": passed_total,
            "ub_reports": ub_reports,
        }

    def case_asan(self, ctx):
        target_dir = ledger.ROOT / "target" / "asan"
        cmd = [
            "cargo",
            "+nightly",
            "test",
            "--manifest-path",
            str(ledger.REPOSITORY / "Cargo.toml"),
            "--locked",
            "--target",
            "x86_64-unknown-linux-gnu",
            "--target-dir",
            str(target_dir),
            "-p",
            "uarch-core",
            "-p",
            "uarch-arch",
            "-p",
            "uarch-detect",
            "--lib",
            "--tests",
        ]
        env = ledger.build_env(
            target_dir,
            {
                "CARGO_NET_OFFLINE": "true",
                "RUSTFLAGS": "-Zsanitizer=address",
                "ASAN_OPTIONS": "detect_leaks=0:abort_on_error=1",
            },
        )
        done = _run_cmd(cmd, cwd=ledger.REPOSITORY, env=env, timeout=600)
        combined = done.stdout + "\n" + done.stderr
        ledger.write_text(ctx.out_dir / "asan.log", combined)
        parsed = parse_cargo_test_output(combined, done.returncode)
        failures = parsed["failed"] + (0 if parsed["ok"] else 1)
        return {
            "checks": parsed["passed"],
            "failures": failures,
            "sanitizer_reports": parsed["sanitizer_reports"],
        }

    def case_tsan(self, ctx):
        threads = 8
        iterations = 250 if ctx.mode == "quick" else 500
        crate_dir = ctx.out_dir / "tsan_harness"
        _write_tsan_harness(crate_dir, threads, iterations)
        target_dir = ledger.ROOT / "target" / "tsan"
        cmd = [
            "cargo",
            "+nightly",
            "run",
            "--offline",
            "-Zbuild-std=std,panic_abort",
            "--manifest-path",
            str(crate_dir / "Cargo.toml"),
            "--target",
            "x86_64-unknown-linux-gnu",
            "--target-dir",
            str(target_dir),
        ]
        env = ledger.build_env(
            target_dir,
            {
                "CARGO_NET_OFFLINE": "true",
                "RUSTFLAGS": "-Zsanitizer=thread",
            },
        )
        done = _run_cmd(cmd, cwd=crate_dir, env=env, timeout=600)
        ledger.write_text(ctx.out_dir / "tsan.log", done.stdout + "\n" + done.stderr)
        return parse_tsan_output(done.stdout, done.stderr, done.returncode)

    def case_neg_oracle_miri(self, ctx):
        driver = self._ensure_driver()
        base = _run_cmd([driver, "--inputs", "10000", "--seed", "1"], timeout=120)
        ledger.write_text(ctx.out_dir / "neg_oracle_baseline.log", base.stdout + base.stderr)
        try:
            base_payload = parse_driver_json(base.stdout)
        except ValueError:
            base_payload = None
        baseline_ok = evaluate_oracle_gate(base_payload, base.returncode)

        mut1 = _run_cmd([driver, "--inputs", "10000", "--seed", "1", "--inject-bit-flip"], timeout=120)
        ledger.write_text(ctx.out_dir / "neg_oracle_mutant.log", mut1.stdout + mut1.stderr)
        try:
            mut1_payload = parse_driver_json(mut1.stdout)
        except ValueError:
            mut1_payload = None
        oracle_mutant_caught = (
            not evaluate_oracle_gate(mut1_payload, mut1.returncode)
            and isinstance(mut1_payload, dict)
            and int(mut1_payload.get("mismatches", 0)) > 0
        )

        miri_crate = ctx.out_dir / "miri_ub_mutant"
        _write_miri_ub_mutant(miri_crate)
        # Keep the zero-dependency mutant's target dir inside its own out_dir so
        # cargo-miri runner stubs never retain a deleted out_dir manifest path.
        miri_target = miri_crate / "target"
        mut2 = _run_cmd(
            [
                "cargo",
                "+nightly",
                "miri",
                "test",
                "--offline",
                "--manifest-path",
                str(miri_crate / "Cargo.toml"),
                "--target-dir",
                str(miri_target),
            ],
            cwd=miri_crate,
            env=ledger.build_env(miri_target, {"CARGO_NET_OFFLINE": "true", "MIRIFLAGS": ""}),
            timeout=300,
        )
        mut2_combined = mut2.stdout + "\n" + mut2.stderr
        ledger.write_text(ctx.out_dir / "neg_miri_ub_mutant.log", mut2_combined)
        miri_mutant_caught = evaluate_miri_ub_caught(mut2_combined, mut2.returncode)

        return evaluate_neg_oracle_miri(baseline_ok, oracle_mutant_caught, miri_mutant_caught)


def main(argv=None):
    runner = FormalSuiteRunner()
    functions = {
        f"{SUITE}.oracle_arithmetic_bits_arch": runner.case_oracle,
        **{
            f"{SUITE}.{target}": (lambda ctx, t=target: runner.case_fuzz(t, ctx))
            for target in FUZZ_TARGETS
        },
        f"{SUITE}.miri_sb_tb_matrix": runner.case_miri,
        f"{SUITE}.san_nightly_asan": runner.case_asan,
        f"{SUITE}.san_nightly_tsan": runner.case_tsan,
        f"{SUITE}.neg_oracle_or_miri_ub_injected": runner.case_neg_oracle_miri,
    }
    return ledger.suite_main(SUITE, functions, argv)


if __name__ == "__main__":
    sys.exit(main())
