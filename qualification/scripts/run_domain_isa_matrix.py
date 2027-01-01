"""Run the domain_isa_matrix qualification suite and emit results.jsonl."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import ledger
import prepare_host

SUITE = "domain_isa_matrix"
VIOLATION = "unverified_domain_rejected"
VALID_MULTI_EVIDENCE = frozenset({"PerCpuCpuidDevice", "ProcCpuinfoCrossChecked"})


def _run_cmd(argv, *, cwd=None, env=None, timeout=180):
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
    """Parse the final JSON object emitted on stdout by a qualification driver."""
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            data = json.loads(stripped)
            if isinstance(data, dict):
                return data
    raise ValueError("driver produced no JSON object on stdout")


def parse_cpu_list(spec):
    """Expand a Linux taskset CPU list such as '0' or '0,1' or '0-2' into sorted CPU IDs."""
    cpus = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"empty CPU entry in {spec!r}")
        if "-" in part:
            start_s, _, end_s = part.partition("-")
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"reversed range in {spec!r}")
            cpus.extend(range(start, end + 1))
        else:
            cpus.append(int(part))
    return sorted(set(cpus))


def evaluate_live_domains(observations, expected_lists):
    """Validate live taskset domain observations against expected affinity & evidence rules."""
    unverified = 0
    failures = 0
    if len(observations) != len(expected_lists):
        failures += abs(len(observations) - len(expected_lists))
    for cpu_list, obs in zip(expected_lists, observations):
        expected_cpus = parse_cpu_list(cpu_list)
        returncode = obs.get("returncode", 1)
        payload = obs.get("payload")
        if returncode != 0 or not isinstance(payload, dict):
            failures += 1
            unverified += 1
            continue
        evidence = payload.get("evidence")
        degraded = payload.get("degraded_to_scalar", True)
        homog_ok = payload.get("require_homogeneous_ok", False)
        observed_cpus = payload.get("affinity_cpus")
        if degraded is not False or evidence == "UnverifiedFallback" or homog_ok is not True:
            unverified += 1
            failures += 1
            continue
        if observed_cpus != expected_cpus:
            failures += 1
        if len(expected_cpus) == 1:
            if evidence != "DirectSingleton":
                failures += 1
        else:
            if evidence not in VALID_MULTI_EVIDENCE:
                failures += 1
    return {
        "domains": len(observations),
        "unverified_domains": unverified,
        "failures": failures,
    }


def extract_llvm_function(ir_text, symbol_fragment):
    """Return the body of the first LLVM IR function definition whose symbol matches fragment."""
    pattern = re.compile(
        rf"^define\b[^\n]*{re.escape(symbol_fragment)}[^\n]*\{{(.*?)^\}}",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(ir_text)
    return match.group(1) if match else None


def _eval_operand(token, env):
    token = token.strip().rstrip(",")
    if token == "true":
        return 1
    if token == "false":
        return 0
    if token in env:
        return env[token]
    return int(token, 0)


def _eval_ir_body(body, auxv, callees=None):
    """Deterministically execute a compiled AArch64 hwcap LLVM IR function body."""
    blocks, order = {}, []
    current = "entry"
    for raw in body.splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        if re.match(r"^[A-Za-z0-9_.-]+:$", line):
            current = line[:-1]
            blocks.setdefault(current, [])
            order.append(current)
        else:
            if current not in blocks:
                blocks[current] = []
                order.append(current)
            blocks[current].append(line)
    if not order:
        raise ValueError("empty LLVM IR function body")
    env, prev, block = {}, None, order[0]
    for _ in range(64):
        insns = blocks[block]
        idx = 0
        while idx < len(insns) and " = phi " in insns[idx]:
            lhs, rhs = insns[idx].split(" = phi ", 1)
            pairs = re.findall(r"\[\s*([^,\]]+),\s*%([A-Za-z0-9_.-]+)\s*\]", rhs)
            matched = [val for val, pred in pairs if pred == prev]
            if len(matched) != 1:
                raise ValueError(f"unresolved phi {insns[idx]} from {prev}")
            env[lhs.strip()] = _eval_operand(matched[0], env)
            idx += 1
        jumped = False
        for line in insns[idx:]:
            if m := re.match(r"^ret\s+i1\s+(.+)$", line):
                return bool(_eval_operand(m.group(1), env))
            if m := re.match(r"^br\s+label\s+%([A-Za-z0-9_.-]+)$", line):
                prev, block, jumped = block, m.group(1), True
                break
            if m := re.match(r"^br\s+i1\s+([^,]+),\s*label\s+%([A-Za-z0-9_.-]+),\s*label\s+%([A-Za-z0-9_.-]+)$", line):
                cond = bool(_eval_operand(m.group(1), env))
                prev, block, jumped = block, (m.group(2) if cond else m.group(3)), True
                break
            if " = " not in line:
                raise ValueError(f"unsupported IR terminator/op: {line}")
            lhs, rhs = (part.strip() for part in line.split(" = ", 1))
            if m := re.search(r"@getauxval\(\s*i64\b[^)]*\b(\d+)\b\s*\)", rhs):
                kind = int(m.group(1))
                if kind not in auxv:
                    raise ValueError(f"unexpected getauxval({kind})")
                env[lhs] = auxv[kind]
            elif callees and (m := re.search(r"call\b[^@]*@([A-Za-z0-9_.$]+)\(\s*\)", rhs)):
                target = m.group(1)
                fn_body = next((b for k, b in callees.items() if k in target), None)
                if fn_body is None:
                    raise ValueError(f"unexpected IR call @{target}")
                env[lhs] = int(_eval_ir_body(fn_body, auxv, callees))
            elif m := re.match(r"^(and|or|xor|lshr|shl)\s+i\d+\s+([^,]+),\s*([^\s,]+)", rhs):
                op, a, b = m.group(1), _eval_operand(m.group(2), env), _eval_operand(m.group(3), env)
                ops = {"and": a & b, "or": a | b, "xor": a ^ b, "lshr": (a & ((1 << 64) - 1)) >> b, "shl": (a << b) & ((1 << 64) - 1)}
                env[lhs] = ops[op]
            elif m := re.match(r"^icmp\s+(eq|ne|ugt|uge|ult|ule)\s+i\d+\s+([^,]+),\s*([^\s,]+)", rhs):
                pred, a, b = m.group(1), _eval_operand(m.group(2), env), _eval_operand(m.group(3), env)
                cmps = {"eq": a == b, "ne": a != b, "ugt": a > b, "uge": a >= b, "ult": a < b, "ule": a <= b}
                env[lhs] = int(cmps[pred])
            elif m := re.match(r"^select\s+i1\s+([^,]+),\s*i\d+\s+([^,]+),\s*i\d+\s+([^\s,]+)", rhs):
                env[lhs] = _eval_operand(m.group(2), env) if _eval_operand(m.group(1), env) else _eval_operand(m.group(3), env)
            elif m := re.match(r"^(trunc|zext)\s+i\d+\s+([^\s]+)\s+to\s+i(\d+)", rhs):
                val, width = _eval_operand(m.group(2), env), int(m.group(3))
                env[lhs] = val & ((1 << width) - 1)
            else:
                raise ValueError(f"unsupported LLVM IR instruction: {line}")
        if not jumped:
            raise ValueError(f"block {block} ended without terminator")
    raise ValueError("LLVM IR evaluator exceeded step limit")


def verify_aarch64_hwcap_ir(ir_text, host_hwcap=None):
    """Execute compiled AArch64 LLVM IR of neon/sve/sve2_supported across all 8 hwcap states."""
    bodies = {
        "neon": extract_llvm_function(ir_text, "14neon_supported") or extract_llvm_function(ir_text, "neon_supported"),
        "sve": extract_llvm_function(ir_text, "13sve_supported") or extract_llvm_function(ir_text, "sve_supported"),
        "sve2": extract_llvm_function(ir_text, "14sve2_supported") or extract_llvm_function(ir_text, "sve2_supported"),
    }
    callees = {"sve_supported": bodies["sve"]} if bodies["sve"] else {}
    checks = {k: bodies[k] is not None for k in ("neon", "sve", "sve2")}
    combinations, mismatches = 0, 0
    for neon_bit in (0, 1):
        for sve_bit in (0, 1):
            for sve2_bit in (0, 1):
                auxv = {16: (neon_bit << 1) | (sve_bit << 22), 26: sve2_bit << 1}
                expected = {"neon": bool(neon_bit), "sve": bool(sve_bit), "sve2": bool(sve_bit and sve2_bit)}
                for key, want in expected.items():
                    if not bodies[key]:
                        mismatches += 1
                        continue
                    try:
                        actual = _eval_ir_body(bodies[key], auxv, callees)
                    except ValueError:
                        checks[key] = False
                        mismatches += 1
                        continue
                    if actual != want:
                        checks[key] = False
                        mismatches += 1
                combinations += 1
    if host_hwcap is not None and host_hwcap.get("target_arch") != "aarch64":
        for key in ("neon", "sve", "sve2"):
            if host_hwcap.get(key) is not False:
                mismatches += 1
    ir_checks = sum(1 for ok in checks.values() if ok)
    return ir_checks, combinations, mismatches, checks


def evaluate_neg_unverified_domain(baseline_ok, runtime_rejected, compile_rejected):
    """Evaluate negative control confirming unverified domains and forged tiers are both rejected."""
    baseline_accepted = 1 if baseline_ok else 0
    rt, comp = int(runtime_rejected), int(compile_rejected)
    mutants_rejected = rt + comp
    metrics = {
        "baseline_accepted": baseline_accepted,
        "mutants_rejected": mutants_rejected,
        "runtime_mutants_rejected": rt,
        "compile_mutants_rejected": comp,
    }
    if baseline_accepted == 1 and rt >= 4 and comp >= 1:
        metrics["violation"] = VIOLATION
    else:
        metrics["violation"] = "unverified_domain_mint_escaped"
    return metrics


class DomainSuiteRunner:
    """Stateful runner caching the built domain_driver binary within one invocation."""

    def __init__(self):
        self._driver = None

    def _ensure_driver(self):
        if self._driver is None:
            bin_dir = ledger.build_driver("domain_driver", profile="release", target_subdir="drivers")
            self._driver = bin_dir / "domain_driver"
        return self._driver

    def case_cpuinfo_and_domain_fsm(self, ctx):
        driver = self._ensure_driver()
        done = _run_cmd([driver, "--mode", "fsm"])
        ledger.write_text(ctx.out_dir / "fsm.log", done.stdout + done.stderr)
        payload = parse_driver_json(done.stdout)
        failures = int(payload.get("failures", 1))
        if done.returncode != 0:
            failures = max(failures, 1)
        return {
            "evidence_kinds": int(payload.get("evidence_kinds", 0)),
            "flag_aliases": int(payload.get("flag_aliases", 0)),
            "rejected_records": int(payload.get("rejected_records", 0)),
            "affinity_changes_rejected": int(payload.get("affinity_changes_rejected", 0)),
            "failures": failures,
        }

    def case_wide_quirks_truth_table(self, ctx):
        driver = self._ensure_driver()
        done = _run_cmd([driver, "--mode", "quirks"])
        ledger.write_text(ctx.out_dir / "quirks.log", done.stdout + done.stderr)
        payload = parse_driver_json(done.stdout)
        mismatches = int(payload.get("mismatches", 1))
        if done.returncode != 0:
            mismatches = max(mismatches, 1)
        return {
            "downclocking_models": int(payload.get("downclocking_models", 0)),
            "combinations": int(payload.get("combinations", 0)),
            "mismatches": mismatches,
        }

    def case_live_host_affinity(self, ctx):
        driver = self._ensure_driver()
        try:
            taskset, _ = prepare_host.find_tool("taskset", "util-linux")
        except prepare_host.Unavailable:
            found = shutil.which("taskset")
            if not found:
                raise
            taskset = Path(found)
        cpu_lists = list(ctx.parameters["live_cpu_lists"])
        observations = []
        for cpu_list in cpu_lists:
            done = _run_cmd([taskset, "-c", cpu_list, driver, "--mode", "live"])
            safe_name = cpu_list.replace(",", "_")
            ledger.write_text(ctx.out_dir / f"live_{safe_name}.log", done.stdout + done.stderr)
            try:
                payload = parse_driver_json(done.stdout)
            except ValueError:
                payload = None
            observations.append({"cpu_list": cpu_list, "returncode": done.returncode, "payload": payload})
        return evaluate_live_domains(observations, cpu_lists)

    def case_aarch64_hwcap_policy(self, ctx):
        driver = self._ensure_driver()
        target_dir = ledger.ROOT / "target" / "aarch64-hwcap"
        ll_path = ctx.out_dir / "uarch_detect_aarch64.ll"
        ll_path.unlink(missing_ok=True)
        cmd = [
            "cargo",
            "+nightly",
            "rustc",
            "--manifest-path",
            str(ledger.REPOSITORY / "Cargo.toml"),
            "--locked",
            "-p",
            "uarch-detect",
            "--lib",
            "--release",
            "--target",
            "aarch64-unknown-linux-gnu",
            "--target-dir",
            str(target_dir),
            "--",
            f"--emit=llvm-ir={ll_path}",
        ]
        done = _run_cmd(
            cmd,
            cwd=ledger.REPOSITORY,
            env=ledger.build_env(target_dir, {"CARGO_NET_OFFLINE": "true"}),
            timeout=300,
        )
        ledger.write_text(ctx.out_dir / "aarch64_ir_build.log", done.stdout + done.stderr)
        if done.returncode != 0:
            raise RuntimeError(f"aarch64 LLVM IR build failed: {done.stderr[-400:]}")
        if not ll_path.is_file():
            matches = sorted(target_dir.rglob("uarch_detect*.ll"), key=lambda p: p.stat().st_mtime)
            if not matches:
                raise RuntimeError("aarch64 LLVM IR file was not produced")
            ll_path = matches[-1]
        ir_text = ll_path.read_text(encoding="utf-8", errors="replace")
        host_done = _run_cmd([driver, "--mode", "hwcap"])
        ledger.write_text(ctx.out_dir / "host_hwcap.log", host_done.stdout + host_done.stderr)
        host_payload = parse_driver_json(host_done.stdout) if host_done.returncode == 0 else None
        ir_checks, combinations, mismatches, ir_details = verify_aarch64_hwcap_ir(ir_text, host_payload)
        ledger.write_text(ctx.out_dir / "aarch64_ir_checks.json", json.dumps(ir_details, indent=2) + "\n")
        if host_done.returncode != 0:
            mismatches += 1
        return {
            "combinations": combinations,
            "ir_checks": ir_checks,
            "mismatches": mismatches,
        }

    def case_neg_unverified_domain_mint(self, ctx):
        driver = self._ensure_driver()
        neg_done = _run_cmd([driver, "--mode", "neg_unverified"])
        ledger.write_text(ctx.out_dir / "neg_unverified.log", neg_done.stdout + neg_done.stderr)
        neg_payload = parse_driver_json(neg_done.stdout) if neg_done.returncode == 0 else {}
        baseline_ok = neg_done.returncode == 0 and int(neg_payload.get("baseline_accepted", 0)) == 1
        runtime_rejected = int(neg_payload.get("mutants_rejected", 0))

        crate_dir = ctx.out_dir / "forge_tier_mutant"
        src_dir = crate_dir / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        arch_path = (ledger.REPOSITORY / "crates/uarch-arch").resolve().as_posix()
        tiers_path = (ledger.REPOSITORY / "crates/uarch-tiers").resolve().as_posix()
        ledger.write_text(
            crate_dir / "Cargo.toml",
            "\n".join([
                "[workspace]",
                "",
                "[package]",
                'name = "forge-tier-mutant"',
                'version = "0.1.0"',
                'edition = "2024"',
                'publish = false',
                "",
                "[dependencies]",
                f'uarch-arch = {{ path = "{arch_path}", default-features = false }}',
                f'uarch-tiers = {{ path = "{tiers_path}", default-features = false }}',
                "",
            ]),
        )
        ledger.write_text(
            src_dir / "lib.rs",
            "\n".join([
                "#![forbid(unsafe_code)]",
                "pub fn forge_v4() -> uarch_arch::Tier {",
                "    uarch_arch::Tier::from(uarch_tiers::TierId::X86V4)",
                "}",
                "",
            ]),
        )
        shutil.copy2(ledger.REPOSITORY / "Cargo.lock", crate_dir / "Cargo.lock")
        target_dir = ledger.ROOT / "target" / "domain-neg"
        forge_done = _run_cmd(
            [
                "cargo",
                "+nightly",
                "check",
                "--offline",
                "--manifest-path",
                str(crate_dir / "Cargo.toml"),
                "--target-dir",
                str(target_dir),
            ],
            cwd=crate_dir,
            env=ledger.build_env(target_dir, {"CARGO_NET_OFFLINE": "true"}),
            timeout=180,
        )
        ledger.write_text(ctx.out_dir / "forge_tier_mutant.log", forge_done.stdout + forge_done.stderr)
        compile_rejected = (
            1
            if forge_done.returncode != 0
            and any(code in forge_done.stderr for code in ("E0308", "E0277", "E0133"))
            else 0
        )
        return evaluate_neg_unverified_domain(baseline_ok, runtime_rejected, compile_rejected)


def main(argv=None):
    runner = DomainSuiteRunner()
    functions = {
        f"{SUITE}.cpuinfo_and_domain_fsm": runner.case_cpuinfo_and_domain_fsm,
        f"{SUITE}.wide_quirks_truth_table": runner.case_wide_quirks_truth_table,
        f"{SUITE}.live_host_affinity": runner.case_live_host_affinity,
        f"{SUITE}.aarch64_hwcap_policy": runner.case_aarch64_hwcap_policy,
        f"{SUITE}.neg_unverified_domain_mint": runner.case_neg_unverified_domain_mint,
    }
    return ledger.suite_main(SUITE, functions, argv)


if __name__ == "__main__":
    sys.exit(main())
