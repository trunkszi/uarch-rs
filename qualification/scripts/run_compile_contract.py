"""Pillar 2 qualification suite: const-fn parity, trybuild UI, bare-metal no_std, hygiene."""
import json
import re
import subprocess
import sys
from pathlib import Path

import ledger
import prepare_host

SUITE = "compile_contract"

_ALLOC_PATTERNS = ("_ZN5alloc", "alloc::", "__rust_alloc", "__rust_dealloc", "__rust_realloc")
_PANIC_PATTERNS = ("panicking", "panic_bounds_check", "panic_fmt", "slice_end_index_len_fail")


def _is_std_symbol(symbol):
    if "_ZN3std" in symbol or "std::" in symbol or "rust_begin_unwind" in symbol:
        return True
    return bool(re.search(r"_3std\d", symbol))


def _is_alloc_symbol(symbol):
    if any(pat in symbol for pat in _ALLOC_PATTERNS):
        return True
    return bool(re.search(r"_5alloc\d", symbol))


def _is_panic_symbol(symbol):
    return any(pat in symbol for pat in _PANIC_PATTERNS)


def parse_nm_symbols(nm_text):
    """Parse llvm-nm --defined-only / --undefined-only lines into symbol names."""
    names = []
    for raw in nm_text.splitlines():
        line = raw.strip()
        if not line or line.endswith(":") or "no symbols" in line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("U", "u", "w", "W"):
            names.append(parts[-1])
        elif len(parts) >= 3 and len(parts[1]) == 1:
            names.append(parts[-1])
    return names


def audit_nostd_symbols(defined_text, undefined_text, rlib_undefined_texts=()):
    """Check bare-metal object and dependency rlibs for std, alloc, and hot panic symbols."""
    defined = parse_nm_symbols(defined_text)
    undefined = parse_nm_symbols(undefined_text)
    rlib_undef = []
    for text in rlib_undefined_texts:
        rlib_undef.extend(parse_nm_symbols(text))

    all_syms = defined + undefined + rlib_undef
    std_hits = [s for s in all_syms if _is_std_symbol(s)]
    alloc_hits = [s for s in all_syms if _is_alloc_symbol(s)]
    hot_panic_hits = [s for s in (defined + undefined) if _is_panic_symbol(s)]
    exported_hot = sorted(s for s in defined if s.startswith("nostd_"))
    return {
        "std_symbols": len(std_hits),
        "alloc_symbols": len(alloc_hits),
        "hot_panic_symbols": len(hot_panic_hits),
        "exported_hot_symbols": exported_hot,
        "std_hits": std_hits[:10],
        "alloc_hits": alloc_hits[:10],
        "hot_panic_hits": hot_panic_hits[:10],
    }


def parse_trybuild_output(output_text):
    """Parse trybuild stdout lines into passed, failed, and unexpected counts."""
    passed = []
    failed = []
    unexpected = []
    for line in output_text.splitlines():
        m_fail = re.search(r"test\s+(\S+\.rs)\s+\[should fail to compile\]\s+\.\.\.\s+(\S+)", line)
        if m_fail:
            fixture, status = m_fail.group(1), m_fail.group(2)
            if status == "ok":
                failed.append(fixture)
            else:
                unexpected.append(f"{fixture}: {status}")
            continue
        m_pass = re.search(r"test\s+(\S+\.rs)\s+(?:\[should pass\]\s+)?\.\.\.\s+(\S+)", line)
        if m_pass:
            fixture, status = m_pass.group(1), m_pass.group(2)
            if status == "ok":
                passed.append(fixture)
            else:
                unexpected.append(f"{fixture}: {status}")
    return {
        "executed_pass": len(passed),
        "executed_fail": len(failed),
        "unexpected": unexpected,
    }


def audit_hygiene_source(source_text, required_macros):
    """Verify external consumer uses no prelude, defines shadowed items, and invokes all macros."""
    problems = []
    if re.search(r"\buse\s+uarch::prelude::\*", source_text):
        problems.append("forbidden prelude wildcard import found")
    shadow_matches = re.findall(
        r"^\s*pub\s+(?:struct|mod)\s+(Result|Option|Copy|Clone|Vec|core|uarch_core|uarch_arch)\b",
        source_text,
        re.M,
    )
    missing_macros = []
    for macro in required_macros:
        if f"uarch::{macro}" not in source_text:
            missing_macros.append(macro)
    if missing_macros:
        problems.append(f"missing explicit macro invocations: {missing_macros}")
    return {
        "macros_found": len(required_macros) - len(missing_macros),
        "shadowed_items": len(set(shadow_matches)),
        "problems": problems,
    }


def _run_cmd(argv, cwd=None, env=None, check=True):
    done = subprocess.run(
        [str(x) for x in argv],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        check=False,
    )
    if check and done.returncode != 0:
        raise RuntimeError(
            f"command failed ({done.returncode}): {' '.join(map(str, argv))}\n"
            f"{done.stderr[-1200:] or done.stdout[-1200:]}"
        )
    return done


def case_const_fn_runtime_parity(ctx):
    expected_families = ctx.parameters["parity_families"]
    bin_dir = ledger.build_driver("const_parity_driver", profile="release", target_subdir="drivers")
    out = _run_cmd([bin_dir / "const_parity_driver"], env=ledger.clean_env()).stdout
    report = json.loads(out)
    missing = [f for f in expected_families if f not in report.get("per_family", {})]
    if missing:
        raise RuntimeError(f"const_parity_driver omitted families: {missing}")
    return {
        "families": report["families"],
        "mismatches": report["mismatches"],
        "checked_assertions": report["checked_assertions"],
        "per_family": report["per_family"],
    }


def case_trybuild_ui_matrix(_ctx):
    ui_dir = ledger.REPOSITORY / "crates/uarch-macros/tests/ui"
    pass_files = sorted((ui_dir / "pass").rglob("*.rs"))
    fail_files = sorted((ui_dir / "fail").rglob("*.rs"))
    top_fail = sorted((ui_dir / "fail").glob("*.rs"))

    target_dir = ledger.ROOT / "target/trybuild"
    env = ledger.build_env(
        target_dir,
        {
            "RUST_TEST_THREADS": "1",
            "CARGO_TARGET_DIR": str(target_dir),
        },
    )
    env.pop("TRYBUILD", None)
    done = _run_cmd(
        [
            "cargo", "+nightly", "test",
            "--manifest-path", ledger.REPOSITORY / "Cargo.toml",
            "--locked", "-p", "uarch-macros", "--test", "e2e",
            "--target-dir", target_dir,
            "--", "--nocapture",
        ],
        cwd=ledger.REPOSITORY,
        env=env,
        check=False,
    )
    combined = done.stdout + "\n" + done.stderr
    parsed = parse_trybuild_output(combined)
    unexpected = list(parsed["unexpected"])
    if done.returncode != 0:
        unexpected.append(f"cargo test exited with {done.returncode}")
    if parsed["executed_pass"] != len(pass_files):
        unexpected.append(f"executed_pass={parsed['executed_pass']} != {len(pass_files)}")
    if parsed["executed_fail"] != len(top_fail):
        unexpected.append(f"executed_fail={parsed['executed_fail']} != {len(top_fail)}")
    return {
        "fixtures": len(pass_files) + len(fail_files),
        "pass_fixtures": len(pass_files),
        "fail_fixtures": len(fail_files),
        "unexpected_results": len(unexpected),
        "executed_pass": parsed["executed_pass"],
        "executed_fail": parsed["executed_fail"],
        "support_fixtures": len(fail_files) - len(top_fail),
        "unexpected_details": unexpected[:10],
    }


def _find_emitted_object(json_lines, manifest_path, target_name):
    manifest = str(Path(manifest_path).resolve())
    for raw in json_lines.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            msg.get("reason") == "compiler-artifact"
            and msg.get("manifest_path")
            and str(Path(msg["manifest_path"]).resolve()) == manifest
            and (msg.get("target") or {}).get("name") == target_name
        ):
            for filename in msg.get("filenames", []):
                path = Path(filename)
                if path.suffix == ".o" and path.is_file():
                    return path
                if path.suffix == ".rlib" and path.stem.startswith("lib"):
                    cand = path.with_name(f"{path.stem[3:]}.o")
                    if cand.is_file():
                        return cand
    raise RuntimeError(f"missing emitted object for {target_name}")


def case_bare_metal_nostd_purity(ctx):
    crates = ctx.parameters["nostd_crates"]
    target = ctx.parameters["nostd_target"]
    consumer_dir = ledger.ROOT / "consumers/nostd_probe"
    manifest = consumer_dir / "Cargo.toml"
    target_dir = ledger.ROOT / "target/nostd"
    # x86_64-unknown-none uses soft-float by default; uarch-arch declares x86_64 SIMD
    # target_feature functions, which nightly flags under x86_softfloat_sse.
    env = ledger.build_env(
        target_dir,
        {
            "CARGO_PROFILE_RELEASE_LTO": "off",
            "CARGO_ENCODED_RUSTFLAGS": "-A\x1fx86_softfloat_sse",
        },
    )
    done = _run_cmd(
        [
            "cargo", "+nightly", "rustc",
            "--manifest-path", manifest,
            "--locked", "--offline", "--release", "--lib",
            "-Z", "build-std=core",
            "--target", target,
            "--target-dir", target_dir,
            "--message-format=json",
            "--", "--emit=obj,link",
        ],
        cwd=consumer_dir,
        env=env,
    )
    obj = _find_emitted_object(done.stdout, manifest, "nostd_probe")
    nm_bin, _ = prepare_host.find_tool("llvm-nm", r"LLVM version 23\.")
    defined = _run_cmd([nm_bin, "--defined-only", obj]).stdout
    undefined = _run_cmd([nm_bin, "--undefined-only", obj]).stdout

    rlibs_by_name = {}
    for raw in done.stdout.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("reason") != "compiler-artifact":
            continue
        tname = (msg.get("target") or {}).get("name")
        for filename in msg.get("filenames", []):
            path = Path(filename)
            if tname and path.suffix == ".rlib" and path.is_file():
                rlibs_by_name[tname] = path

    rlib_undefs = []
    rlibs_audited = []
    for crate in crates:
        stem = crate.replace("-", "_")
        rlib = rlibs_by_name.get(stem)
        if rlib is None:
            raise RuntimeError(f"missing compiled {crate} rlib in cargo metadata for {target}")
        rlibs_audited.append(crate)
        rlib_undefs.append(_run_cmd([nm_bin, "--undefined-only", rlib]).stdout)

    audit = audit_nostd_symbols(defined, undefined, rlib_undefs)
    if len(audit["exported_hot_symbols"]) < 8:
        raise RuntimeError(f"expected >= 8 exported nostd_* hot symbols, got {audit['exported_hot_symbols']}")
    return {
        "crates": len(rlibs_audited),
        "std_symbols": audit["std_symbols"],
        "alloc_symbols": audit["alloc_symbols"],
        "hot_panic_symbols": audit["hot_panic_symbols"],
        "target": target,
        "exported_hot_symbols": audit["exported_hot_symbols"],
        "softfloat_sse_allowed": True,
    }


def case_external_consumer_hygiene(ctx):
    required_macros = ctx.parameters["hygiene_macros"]
    consumer_dir = ledger.ROOT / "consumers/hygiene_check"
    manifest = consumer_dir / "Cargo.toml"
    src_audit = audit_hygiene_source((consumer_dir / "src/lib.rs").read_text(encoding="utf-8"), required_macros)

    failures = list(src_audit["problems"])
    toolchains = ["nightly", "1.95.0"]
    checked_toolchains = []
    for tc in toolchains:
        tdir = ledger.ROOT / "target" / f"hygiene-{tc}"
        done = _run_cmd(
            [
                "cargo", f"+{tc}", "test",
                "--manifest-path", manifest,
                "--locked", "--offline", "--lib",
                "--target-dir", tdir,
            ],
            cwd=consumer_dir,
            env=ledger.build_env(tdir),
            check=False,
        )
        if done.returncode != 0:
            failures.append(f"hygiene test failed on {tc}: {done.stderr[-400:] or done.stdout[-400:]}")
        else:
            checked_toolchains.append(tc)

    return {
        "macros": src_audit["macros_found"],
        "shadowed_items": src_audit["shadowed_items"],
        "failures": len(failures),
        "toolchains_checked": checked_toolchains,
        "failure_details": failures,
    }


def _compile_contract_snippet(rustc_flags, work_dir, name, source):
    src = work_dir / f"{name}.rs"
    out = work_dir / f"lib{name}.rlib"
    src.write_text(source, encoding="utf-8")
    done = _run_cmd(
        [
            "rustc", "+nightly", "--edition=2024", "--crate-type=lib",
            "-o", out, *rustc_flags, src,
        ],
        env=ledger.clean_env(),
        check=False,
    )
    return done.returncode == 0, done.stderr


def case_neg_forged_token_or_padding_escape(ctx):
    target_dir = ledger.ROOT / "target/contract-neg"
    done = _run_cmd(
        [
            "cargo", "+nightly", "build",
            "--manifest-path", ledger.REPOSITORY / "Cargo.toml",
            "--locked", "-p", "uarch", "--no-default-features",
            "--lib", "--message-format=json", "--target-dir", target_dir,
        ],
        cwd=ledger.REPOSITORY,
        env=ledger.build_env(target_dir),
    )
    uarch_rlib, uarch_rmeta, dep_dirs = None, None, set()
    for raw in done.stdout.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("reason") != "compiler-artifact":
            continue
        tname = (msg.get("target") or {}).get("name")
        for filename in msg.get("filenames", []):
            path = Path(filename)
            if path.suffix in (".rlib", ".rmeta", ".so") and path.is_file():
                dep_dirs.add(path.parent)
                if tname == "uarch" and path.suffix == ".rlib":
                    uarch_rlib = path
                elif tname == "uarch" and path.suffix == ".rmeta":
                    uarch_rmeta = path
    if uarch_rlib is None:
        raise RuntimeError("missing compiled uarch rlib for negative compile-contract check")
    flags = ["--extern", f"uarch={uarch_rlib}"]
    if uarch_rmeta is not None:
        flags += ["--extern", f"uarch={uarch_rmeta}"]
    for dep in sorted(dep_dirs):
        flags += ["-L", f"dependency={dep}"]

    work = ctx.out_dir / "neg_compile_contract"
    work.mkdir(parents=True, exist_ok=True)

    baseline_src = (
        "#![no_std]\n"
        "#[uarch::register_pass]\n"
        "#[derive(Clone, Copy)]\n"
        "pub struct CleanPair { pub a: u64, pub b: u64 }\n"
        "pub fn clean_scalar() -> uarch::Scalar { uarch::Scalar::new() }\n"
    )
    base_ok, base_err = _compile_contract_snippet(flags, work, "baseline", baseline_src)

    mutants = {
        "forged_x86_v4_token": (
            "#![no_std]\n"
            "pub fn forge() -> uarch::X86V4 {\n"
            "    uarch::X86V4::new_unchecked()\n"
            "}\n"
        ),
        "padded_register_pass": (
            "#![no_std]\n"
            "#[uarch::register_pass]\n"
            "#[derive(Clone, Copy)]\n"
            "pub struct Padded { pub tag: u8, pub value: u64 }\n"
        ),
    }
    expected_markers = {
        "forged_x86_v4_token": ("E0133", "unsafe"),
        "padded_register_pass": ("uarch::register_pass", "size of 9", "size of 16"),
    }
    rejected = 0
    diagnostics = {}
    for name, src in mutants.items():
        ok, err = _compile_contract_snippet(flags, work, name, src)
        matched = (
            all(m in err for m in expected_markers[name])
            if name == "padded_register_pass"
            else any(m in err for m in expected_markers[name])
        )
        if not ok and matched:
            rejected += 1
            diagnostics[name] = err.strip().splitlines()[:6]
        elif not ok:
            diagnostics[name] = ["UNEXPECTED DIAGNOSTIC", *err.strip().splitlines()[:5]]
        else:
            diagnostics[name] = ["UNEXPECTEDLY COMPILED"]

    return {
        "violation": "compile_contract_rejection_caught" if rejected == len(mutants) else "none",
        "baseline_accepted": 1 if base_ok else 0,
        "mutants_rejected": rejected,
        "baseline_error": base_err.strip()[:200] if not base_ok else None,
        "caught_diagnostics": diagnostics,
    }


FUNCTIONS = {
    f"{SUITE}.const_fn_runtime_parity": case_const_fn_runtime_parity,
    f"{SUITE}.trybuild_ui_matrix": case_trybuild_ui_matrix,
    f"{SUITE}.bare_metal_nostd_purity": case_bare_metal_nostd_purity,
    f"{SUITE}.external_consumer_hygiene": case_external_consumer_hygiene,
    f"{SUITE}.neg_forged_token_or_padding_escape": case_neg_forged_token_or_padding_escape,
}


if __name__ == "__main__":
    sys.exit(ledger.suite_main(SUITE, FUNCTIONS))
