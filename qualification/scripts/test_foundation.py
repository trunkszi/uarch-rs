"""Offline tests of the uarch-rs qualification foundation. They start no workload and need no toolchain."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import ledger
import prepare_host
import pytest
import run

SPECS = ledger.check_specs()
CASES = {
    "abi_codegen_matrix": "nightly_5cpu_asm_ir_mca msrv_codegen_parity aarch64_abi_ir cpp_ffi_layout_parity",
    "compile_contract": (
        "const_fn_runtime_parity trybuild_ui_matrix bare_metal_nostd_purity external_consumer_hygiene"
    ),
    "formal_fuzz_san": (
        "oracle_arithmetic_bits_arch fuzz_host_parsers fuzz_cpuid_policy fuzz_fast_divisor "
        "fuzz_bit_algebra fuzz_pool_text miri_sb_tb_matrix san_nightly_asan san_nightly_tsan"
    ),
    "domain_isa_matrix": "cpuinfo_and_domain_fsm wide_quirks_truth_table live_host_affinity aarch64_hwcap_policy",
    "coherence_c2c_tma": "c2c_isolated_vs_shared pmu_3pt_branchless_tma abba_mixed_divisor_and_select",
    "gem5_o3_and_parity": "o3_3pt_differential cross_lang_uarch_cpp",
}
CONTROLS = {
    "abi_codegen_matrix.neg_injected_div_or_spill": "codegen_forbidden_opcode_or_spill_caught",
    "abi_codegen_matrix.neg_wrong_branch_weight": "ir_branch_weight_direction_caught",
    "compile_contract.neg_forged_token_or_padding_escape": "compile_contract_rejection_caught",
    "formal_fuzz_san.neg_oracle_or_miri_ub_injected": "oracle_or_miri_ub_defect_caught",
    "domain_isa_matrix.neg_unverified_domain_mint": "unverified_domain_rejected",
    "coherence_c2c_tma.neg_branchy_select_and_64b_sharing": "branch_miss_and_hitm_regression_caught",
    "gem5_o3_and_parity.neg_gem5_checksum_or_branch_regression": "gem5_oracle_or_branch_gate_caught",
}
SUITE = "domain_isa_matrix"
CONTROL = f"{SUITE}.neg_unverified_domain_mint"


def passing_metrics(rules, mode):
    """Metrics that meet every rule exactly at its limit."""
    limits = {name: ledger.rule_for(rule, mode) for name, rule in rules.items()}
    return {name: rule.get("min", rule.get("max")) if isinstance(rule, dict) else rule for name, rule in limits.items()}


def passing_rows(suite=SUITE, mode="quick"):
    spec = SPECS[suite]
    rows = [
        ledger.record(case, mode, "PASS", metrics=passing_metrics(rules, mode))
        for case, rules in spec["cases"].items()
    ]
    return rows + [
        ledger.record(
            case,
            mode,
            "NEG_CAUGHT",
            metrics={"violation": control["violation"], **passing_metrics(control["metrics"], mode)},
        )
        for case, control in spec["negative_controls"].items()
    ]


@pytest.fixture(autouse=True)
def isolated_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "LOCK_PATH", tmp_path / "lock")
    monkeypatch.delenv("QUAL_LOCK_HELD", raising=False)


@pytest.fixture
def spec_copy(tmp_path, monkeypatch):
    """A writable copy of the specifications. The returned function edits one file and renews its checksum."""
    shutil.copytree(ledger.ROOT / "spec", tmp_path / "copy/spec")
    monkeypatch.setattr(ledger, "ROOT", tmp_path / "copy")
    spec = tmp_path / "copy/spec"

    def edit(name, change):
        data = json.loads((spec / name).read_text())
        change(data)
        (spec / name).write_text(json.dumps(data))
        (spec / "SHA256SUMS").write_text(
            "".join(
                f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
                for path in sorted(spec.glob("*.json"))
            )
        )

    edit.path = spec
    return edit


# Specifications


def test_specs_contain_the_agreed_cases():
    assert list(SPECS) == list(CASES)
    for suite, names in CASES.items():
        assert list(SPECS[suite]["cases"]) == [f"{suite}.{name}" for name in names.split()]
    controls = {
        case: control["violation"]
        for spec in SPECS.values()
        for case, control in spec["negative_controls"].items()
    }
    assert controls == CONTROLS
    assert {suite: len(spec["negative_controls"]) for suite, spec in SPECS.items()} == ledger.SUITES


def test_counts_match_parameters():
    def rule(case, metric, mode="quick"):
        return ledger.rule_for(SPECS[case.partition(".")[0]]["cases"][case][metric], mode)

    codegen, contract, formal, domain, coherence, parity = (spec["parameters"] for spec in SPECS.values())
    assert rule("abi_codegen_matrix.nightly_5cpu_asm_ir_mca", "cpus") == len(codegen["x86_cpus"])
    assert rule("abi_codegen_matrix.nightly_5cpu_asm_ir_mca", "mca_cpus") == len(codegen["mca_cpus"])
    assert rule("abi_codegen_matrix.nightly_5cpu_asm_ir_mca", "branch_weights_checked") == len(
        codegen["branch_weight_probes"]
    )
    assert rule("abi_codegen_matrix.nightly_5cpu_asm_ir_mca", "budgeted_probes") == len(codegen["codegen_budgets"])
    assert rule("abi_codegen_matrix.aarch64_abi_ir", "shapes") == len(codegen["aarch64_shapes"])
    assert rule("abi_codegen_matrix.cpp_ffi_layout_parity", "types") == len(codegen["ffi_layout_types"])
    assert rule("compile_contract.const_fn_runtime_parity", "families") == len(contract["parity_families"])
    assert rule("compile_contract.bare_metal_nostd_purity", "crates") == len(contract["nostd_crates"])
    assert rule("compile_contract.external_consumer_hygiene", "macros") == len(contract["hygiene_macros"])
    assert rule("formal_fuzz_san.oracle_arithmetic_bits_arch", "x86_tiers") == len(formal["x86_tiers"])
    assert rule("formal_fuzz_san.miri_sb_tb_matrix", "packages") == len(formal["miri_packages"])
    assert rule("formal_fuzz_san.san_nightly_tsan", "entry_points") == len(formal["concurrent_entry_points"])
    assert rule("domain_isa_matrix.cpuinfo_and_domain_fsm", "evidence_kinds") == len(domain["evidence"])
    assert rule("domain_isa_matrix.cpuinfo_and_domain_fsm", "flag_aliases") == len(domain["linux_flag_aliases"])
    assert rule("domain_isa_matrix.wide_quirks_truth_table", "combinations") == {
        "min": len(domain["downclocking_models"]) * len(domain["environments"]) * len(domain["wide_policies"])
    }
    assert rule("domain_isa_matrix.live_host_affinity", "domains") == len(domain["live_cpu_lists"])
    assert rule("domain_isa_matrix.aarch64_hwcap_policy", "combinations") == {
        "min": 2 ** len(domain["aarch64_features"])
    }
    assert rule("coherence_c2c_tma.c2c_isolated_vs_shared", "layouts") == len(coherence["layouts"])
    assert rule("coherence_c2c_tma.pmu_3pt_branchless_tma", "points") == len(coherence["point_multipliers"])
    assert rule("gem5_o3_and_parity.o3_3pt_differential", "probes") == {"min": len(parity["rust_gem5_probes"])}
    assert rule("gem5_o3_and_parity.o3_3pt_differential", "points") == len(parity["iterations"])
    assert rule("gem5_o3_and_parity.cross_lang_uarch_cpp", "pairs") == len(parity["cross_language_probes"])
    shared = parity["cross_language_shared_runtime_probes"]
    assert rule("gem5_o3_and_parity.cross_lang_uarch_cpp", "shared_runtime_pairs") == len(set(shared)) == len(shared)
    assert set(shared) < set(parity["cross_language_probes"])
    assert set(parity["required_probes"]) <= set(parity["rust_gem5_probes"])
    assert rule("gem5_o3_and_parity.cross_lang_uarch_cpp", "dimensions") == len(parity["cross_language_dimensions"])
    for mode in ledger.MODES:
        assert rule("gem5_o3_and_parity.o3_3pt_differential", "profiles", mode) == len(parity["profiles"][mode])


def test_nostd_crates_exist():
    for crate in SPECS["compile_contract"]["parameters"]["nostd_crates"]:
        assert (ledger.REPOSITORY / "crates" / crate / "Cargo.toml").is_file()


def test_altered_spec_is_rejected(spec_copy):
    ledger.check_specs()
    path = spec_copy.path / "formal_domain_matrix.json"
    path.write_text(path.read_text().replace("1000", "1", 1))
    with pytest.raises(ledger.SpecError, match="checksum mismatch for formal_domain_matrix.json"):
        ledger.check_specs()


def test_unlisted_and_missing_specs_are_rejected(spec_copy):
    (spec_copy.path / "extra.json").write_text("{}")
    with pytest.raises(ledger.SpecError, match="exactly"):
        ledger.check_specs()
    (spec_copy.path / "extra.json").unlink()
    (spec_copy.path / ledger.SCHEMA).unlink()
    with pytest.raises(ledger.SpecError, match="exactly"):
        ledger.check_specs()


@pytest.mark.parametrize("name, change", [
    ("formal_domain_matrix.json", lambda s: s.pop(SUITE)),
    ("formal_domain_matrix.json", lambda s: s[SUITE].pop("tools")),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["tools"].update(taskset="(")),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["cases"].clear()),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["cases"].update({"compile_contract.x": {"n": 1}})),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["cases"].update({f"{SUITE}.x": {"n": True}})),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["cases"].update({f"{SUITE}.x": {"n": {"at_least": 1}}})),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["cases"].update({f"{SUITE}.x": {"errors": 0}})),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["cases"].update({f"{SUITE}.x": {"n": {"max": 5}}})),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["cases"].update({f"{SUITE}.x": {"n": {"quick": 1, "full": 0}}})),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["negative_controls"].clear()),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["negative_controls"][CONTROL].update(violation="")),
    ("formal_domain_matrix.json", lambda s: s[SUITE]["negative_controls"][CONTROL].pop("metrics")),
    ("result_schema.json", lambda s: s["properties"]["suite"]["enum"].pop()),
    ("result_schema.json", lambda s: s.clear()),
])
def test_inconsistent_spec_is_rejected(spec_copy, name, change):
    spec_copy(name, change)
    with pytest.raises(ledger.SpecError):
        ledger.check_specs()


# Records and reconciliation


@pytest.mark.parametrize("change", [
    {"schema_version": 2}, {"schema_version": True}, {"repo": "other"}, {"suite": "other"}, {"case_id": ""},
    {"case_id": 1}, {"mode": "soak"}, {"status": "SKIP"}, {"duration_ms": -1}, {"duration_ms": float("nan")},
    {"duration_ms": True}, {"metrics": []}, {"metrics": {"x": float("inf")}}, {"error": 1}, {"extra": 0},
])
def test_schema_rejects(change):
    row = passing_rows()[0]
    ledger.validate_record(row)
    with pytest.raises(ValueError):
        ledger.validate_record(row | change)


def test_schema_requires_every_field():
    row = passing_rows()[0]
    for name in row:
        with pytest.raises(ValueError):
            ledger.validate_record({key: value for key, value in row.items() if key != name})


def test_ledger_round_trip(tmp_path):
    path = tmp_path / "results.jsonl"
    rows = [*passing_rows(), ledger.record(CONTROL, "quick", "FAIL", error="a\u2028b")]
    ledger.write_ledger(path, rows)
    assert ledger.read_ledger(path) == rows
    path.write_text(path.read_text() + "{}\n")
    with pytest.raises(ValueError, match=f"results.jsonl:{len(rows) + 1}"):
        ledger.read_ledger(path)
    path.write_text("")
    with pytest.raises(ValueError, match="empty"):
        ledger.read_ledger(path)


@pytest.mark.parametrize("mode", ledger.MODES)
@pytest.mark.parametrize("suite", ledger.SUITES)
def test_complete_suite_passes(suite, mode):
    assert ledger.reconcile(passing_rows(suite, mode), suite, mode, SPECS[suite]) == []


@pytest.mark.parametrize("mode", ledger.MODES)
@pytest.mark.parametrize("suite", ledger.SUITES)
def test_every_metric_is_enforced(suite, mode):
    for position, row in enumerate(passing_rows(suite, mode)):
        for name in row["metrics"]:
            rows = passing_rows(suite, mode)
            del rows[position]["metrics"][name]
            problems = ledger.reconcile(rows, suite, mode, SPECS[suite])
            assert len(problems) == 1 and problems[0].startswith(f"{row['case_id']}: ") and name in problems[0]


@pytest.mark.parametrize("change, reason", [
    (lambda rows: rows.pop(0), "cpuinfo_and_domain_fsm: missing"),
    (lambda rows: rows.pop(), "neg_unverified_domain_mint: missing"),
    (lambda rows: rows.append(rows[0]), "repeated"),
    (lambda rows: rows.append(ledger.record(f"{SUITE}.other", "quick", "PASS")), "not a quick case"),
    (lambda rows: rows.append(passing_rows("compile_contract")[0]), "not a quick case"),
    (lambda rows: rows[0].update(mode="full"), "not a quick case"),
    (lambda rows: rows[0].update(status="FAIL", error="lost"), "expected PASS, got FAIL (lost)"),
    (lambda rows: rows[0].update(status="NEG_CAUGHT"), "expected PASS, got NEG_CAUGHT"),
    (lambda rows: rows[0].update(status="SKIP"), "invalid record"),
    (lambda rows: rows[-1].update(status="PASS"), "expected NEG_CAUGHT, got PASS"),
    (lambda rows: rows[-1]["metrics"].pop("violation"), "expected violation unverified_domain_rejected, got None"),
    (lambda rows: rows[-1]["metrics"].update(violation="other"), "expected violation unverified_domain_rejected, got other"),
    (lambda rows: rows[-1]["metrics"].update(baseline_accepted=0), "metric baseline_accepted"),
    (lambda rows: rows[0]["metrics"].update(evidence_kinds=3), "metric evidence_kinds"),
    (lambda rows: rows[0]["metrics"].update(failures=False), "metric failures"),
    (lambda rows: rows[1]["metrics"].update(combinations=47), "metric combinations"),
])
def test_reconcile_reports(change, reason):
    rows = passing_rows()
    change(rows)
    assert any(reason in problem for problem in ledger.reconcile(rows, SUITE, "quick", SPECS[SUITE]))


@pytest.mark.parametrize("value, accepted", [(98.9, False), (99, True), (100.4, True), (101, True), (101.1, False)])
def test_reconcile_applies_both_limits(value, accepted):
    suite, rows = "coherence_c2c_tma", passing_rows("coherence_c2c_tma")
    next(row for row in rows if "tma_sum_percent" in row["metrics"])["metrics"]["tma_sum_percent"] = value
    assert (ledger.reconcile(rows, suite, "quick", SPECS[suite]) == []) is accepted


# Suite programs


def suite_functions(**replaced):
    functions = {row["case_id"]: lambda _ctx, metrics=row["metrics"]: metrics for row in passing_rows()}
    return functions | {f"{SUITE}.{name}": function for name, function in replaced.items()}


def test_suite_main_records_every_case(tmp_path):
    contexts = []

    def live(ctx):
        contexts.append(ctx)
        assert os.environ["QUAL_LOCK_HELD"] == "1"
        return passing_metrics(SPECS[SUITE]["cases"][f"{SUITE}.live_host_affinity"], "quick")

    assert ledger.suite_main(SUITE, suite_functions(live_host_affinity=live), ["--out-dir", str(tmp_path)]) == 0
    rows = ledger.read_ledger(tmp_path / ledger.RESULTS)
    assert ledger.reconcile(rows, SUITE, "quick", SPECS[SUITE]) == []
    assert contexts == [ledger.RunContext("quick", tmp_path, False, SPECS[SUITE]["parameters"])]


@pytest.mark.parametrize("name, metrics, error", [
    ("live_host_affinity", None, "case aborted"),
    ("live_host_affinity", {"domains": 1, "unverified_domains": 0, "failures": 0}, "metric domains is 1"),
    ("live_host_affinity", {"domains": float("nan")}, "case aborted"),
    ("neg_unverified_domain_mint", {"baseline_accepted": 1, "mutants_rejected": 1}, "expected violation"),
])
def test_suite_main_fails_broken_case(tmp_path, capsys, name, metrics, error):
    functions = suite_functions(**{name: lambda _ctx: metrics})
    assert ledger.suite_main(SUITE, functions, ["--out-dir", str(tmp_path)]) == 1
    rows = {row["case_id"]: row for row in ledger.read_ledger(tmp_path / ledger.RESULTS)}
    assert [case for case, row in rows.items() if row["status"] == "FAIL"] == [f"{SUITE}.{name}"]
    assert error in rows[f"{SUITE}.{name}"]["error"] and error in capsys.readouterr().err


# Host lock and environment


def test_child_environment(monkeypatch):
    monkeypatch.setenv("LD_PRELOAD", "original.so")
    assert "LD_PRELOAD" not in ledger.clean_env({"LD_PRELOAD": "extra.so"})
    assert ledger.clean_env({"A": "b"})["A"] == "b"
    assert os.environ["LD_PRELOAD"] == "original.so"


def lock_is_free():
    with ledger.LOCK_PATH.open() as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def test_nested_lock_does_not_wait():
    with ledger.heavy_lock():
        assert ledger.clean_env()["QUAL_LOCK_HELD"] == "1" and not lock_is_free()
        with ledger.heavy_lock():
            pass
        assert os.environ["QUAL_LOCK_HELD"] == "1" and not lock_is_free()
    assert "QUAL_LOCK_HELD" not in os.environ and lock_is_free()


def test_stale_claim_still_locks(monkeypatch):
    monkeypatch.setenv("QUAL_LOCK_HELD", "1")
    with ledger.heavy_lock():
        assert not lock_is_free()
    assert lock_is_free() and os.environ["QUAL_LOCK_HELD"] == "1"


def test_outer_lock_waits(monkeypatch):
    modes = []
    monkeypatch.setattr(ledger.fcntl, "flock", lambda _descriptor, mode: modes.append(mode))
    with ledger.heavy_lock():
        pass
    assert modes == [fcntl.LOCK_EX]


def test_lock_file_is_never_followed(tmp_path):
    target = tmp_path / "target"
    ledger.LOCK_PATH.symlink_to(target)
    with pytest.raises(OSError), ledger.heavy_lock():
        pass
    assert not target.exists()


# Driver builds


@pytest.fixture
def commands(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(ledger, "ROOT", tmp_path / "qualification")
    monkeypatch.setattr(ledger, "REPOSITORY", tmp_path)
    monkeypatch.setattr(ledger.subprocess, "run", lambda argv, **options: calls.append((argv, options)))
    return calls


def test_build_driver_is_targeted_and_bounded(commands, monkeypatch, tmp_path):
    monkeypatch.setenv("CARGO_BUILD_JOBS", "64")
    monkeypatch.setenv("LD_PRELOAD", "allocator.so")
    out = ledger.build_driver("oracle_driver", "domain_driver", profile="release", target_subdir="slice")
    assert out == tmp_path / "qualification/target/slice/release"
    [(argv, options)] = commands
    assert "--bin" in argv and "oracle_driver" in argv and "domain_driver" in argv
    assert "--release" in argv and "--locked" in argv
    env = options["env"]
    assert options["check"] and env["CARGO_BUILD_JOBS"] == "3" and "LD_PRELOAD" not in env
    assert Path(env["TMPDIR"]).is_relative_to(tmp_path / "qualification/target/slice")


@pytest.mark.parametrize("bins", [(), ("all",)])
def test_build_driver_requires_named_targets(commands, bins):
    with pytest.raises(ValueError):
        ledger.build_driver(*bins)
    assert commands == []


# Host report


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Create fake programs. PATH contains only tmp_path/bin."""
    shell = shutil.which("sh")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setenv("TOOLCHAIN_ROOT", str(tmp_path / "sdk"))

    def create(name, output, code=0):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!{shell}\necho '{output}'\nexit {code}\n")
        path.chmod(0o755)
        return path

    return create


def test_find_tool_skips_broken_wrapper(program, tmp_path):
    program("bin/perf", "WARNING: perf not found for kernel", 2)
    older = program("usr/lib/linux-tools-1/perf", "perf version 1.0")
    assert prepare_host.find_tool("perf", "^perf version", tmp_path) == (older, "perf version 1.0")


def test_find_tool_reports_wrong_version(program, tmp_path):
    program("bin/cmake", "cmake version 2.8.0")
    with pytest.raises(prepare_host.Unavailable, match="does not match"):
        prepare_host.find_tool("cmake", r"cmake version 3\.", tmp_path)
    with pytest.raises(prepare_host.Unavailable, match="not found"):
        prepare_host.find_tool("taskset", "", tmp_path)


def fake_host(monkeypatch, missing=()):
    def find(name, *_):
        if name in missing:
            raise prepare_host.Unavailable("not found")
        return Path("tool") / name, "version 1"

    monkeypatch.setattr(prepare_host, "find_tool", find)
    monkeypatch.setattr(prepare_host, "_find_rust_toolchain", lambda tc, _: find(f"rustc-{tc}"))
    monkeypatch.setattr(prepare_host, "_find_miri", lambda _: find("cargo-miri"))
    monkeypatch.setattr(prepare_host, "_find_c2c", lambda: find("perf c2c"))
    monkeypatch.setattr(prepare_host, "find_reference", lambda: find("uarch-cpp"))


def test_host_report_covers_every_tool(monkeypatch, capsys):
    fake_host(monkeypatch)
    assert prepare_host.main(["--check", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ready"] and report["errors"] == []
    assert {
        "cargo", "rustc-nightly", "rustc-msrv", "cargo-fuzz", "cargo-miri", "clang-glibc",
        "cmake", "ninja", "llvm-objdump", "llvm-nm", "llvm-readobj", "llvm-size", "llvm-mca",
        "gem5.opt", "perf", "perf c2c", "AMDuProfCLI", "AMDuProfPcm", "taskset", "uarch-cpp",
    } <= report["tools"].keys()


def test_host_report_names_missing_tools(monkeypatch, capsys):
    fake_host(monkeypatch, missing=("gem5.opt",))
    assert prepare_host.main(["--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert not report["ready"] and report["errors"] == ["gem5.opt: not found"]
    assert prepare_host.main(["--suite", "domain_isa_matrix"]) == 0


# Orchestration


WRITES_ROWS = """
import argparse, json, os, sys
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument("--mode")
parser.add_argument("--out-dir", type=Path)
parser.add_argument("--strict-tools", action="store_true")
args = parser.parse_args()
assert args.mode == "quick" and "LD_PRELOAD" not in os.environ and os.environ["QUAL_LOCK_HELD"] == "1"
rows = Path(__file__).with_suffix(".jsonl").read_text()
(args.out_dir / "results.jsonl").write_text(rows)
"""


@pytest.fixture
def programs(tmp_path, monkeypatch):
    """Install fake suite programs in place of the real ones."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    monkeypatch.setattr(run, "SCRIPTS", scripts)
    monkeypatch.setattr(prepare_host, "inspect", lambda _suites: {"tools": {}, "errors": [], "ready": True})
    monkeypatch.setenv("LD_PRELOAD", "")

    def install(suite, rows=None, source=WRITES_ROWS):
        (scripts / f"run_{suite}.py").write_text(source)
        (scripts / f"run_{suite}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in (passing_rows(suite) if rows is None else rows))
        )

    return install


def test_run_all_passes(programs, tmp_path, capsys):
    for suite in ledger.SUITES:
        programs(suite)
    assert run.main(["--out-dir", str(tmp_path / "out"), "--strict-tools"]) == 0
    rows = ledger.read_ledger(tmp_path / "out/results.jsonl")
    assert len(rows) == 33 and sum(row["status"] == "NEG_CAUGHT" for row in rows) == 7
    assert json.loads((tmp_path / "out/host.json").read_text())["ready"]
    assert "PASS: " in capsys.readouterr().out


@pytest.mark.parametrize("rows, source, reason", [
    (lambda: passing_rows()[1:], WRITES_ROWS, "cpuinfo_and_domain_fsm: missing"),
    (lambda: ledger.failed_rows(SUITE, "quick", "broken"), WRITES_ROWS, "expected PASS, got FAIL (broken)"),
    (passing_rows, WRITES_ROWS + "sys.exit(3)\n", "exited with 3"),
    (passing_rows, "", "left no usable results"),
    (lambda: [{"status": "PASS"}], WRITES_ROWS, "left no usable results"),
])
def test_run_reports_broken_suite(programs, tmp_path, capsys, rows, source, reason):
    programs(SUITE, rows(), source)
    assert run.main(["--suite", SUITE, "--out-dir", str(tmp_path / "out")]) == 1
    assert reason in capsys.readouterr().err


def test_run_fails_without_suite_program(programs, tmp_path, capsys):
    assert run.main(["--suite", SUITE, "--out-dir", str(tmp_path / "out")]) == 1
    rows = ledger.read_ledger(tmp_path / "out/results.jsonl")
    assert {row["status"] for row in rows} == {"FAIL"} and len(rows) == 5
    assert f"run_{SUITE}.py does not exist" in capsys.readouterr().err


def test_run_ignores_results_of_earlier_run(programs, tmp_path):
    programs(SUITE)
    arguments = ["--suite", SUITE, "--out-dir", str(tmp_path / "out")]
    assert run.main(arguments) == 0
    programs(SUITE, source="")
    assert run.main(arguments) == 1


def test_strict_run_stops_without_tools(programs, tmp_path, monkeypatch, capsys):
    programs(SUITE)
    report = {"tools": {}, "errors": ["perf: not found"], "ready": False}
    monkeypatch.setattr(prepare_host, "inspect", lambda _suites: report)
    arguments = ["--suite", SUITE, "--out-dir", str(tmp_path / "out")]
    assert run.main([*arguments, "--strict-tools"]) == 2
    assert not (tmp_path / "out/results.jsonl").exists() and "perf: not found" in capsys.readouterr().err
    assert run.main(arguments) == 0


def test_run_rejects_altered_spec(spec_copy, programs, tmp_path):
    programs(SUITE)
    (spec_copy.path / "SHA256SUMS").write_text("")
    assert run.main(["--suite", SUITE, "--out-dir", str(tmp_path / "out")]) == 2
    assert not (tmp_path / "out").exists()


LEAVES_CHILD = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open(__file__ + ".pid", "w") as stream:
    stream.write(str(child.pid))
time.sleep(60)
"""


def is_running(pid):
    with contextlib.suppress(FileNotFoundError):
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    return False


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_timeout_stops_the_whole_group(programs, tmp_path, monkeypatch, capsys):
    programs(SUITE, source=LEAVES_CHILD)
    monkeypatch.setitem(run.TIMEOUT_SECONDS, "quick", 1)
    assert run.main(["--suite", SUITE, "--out-dir", str(tmp_path / "out")]) == 1
    assert "timed out" in capsys.readouterr().err
    pid = int((tmp_path / f"scripts/run_{SUITE}.py.pid").read_text())
    wait_until(lambda: not is_running(pid))


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_termination_stops_the_whole_group(programs, tmp_path, signum):
    programs(SUITE, source=LEAVES_CHILD)
    marker = tmp_path / f"scripts/run_{SUITE}.py.pid"
    main = textwrap.dedent(f"""
        import signal, sys
        from pathlib import Path
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        sys.path.insert(0, {str(Path(run.__file__).parent)!r})
        import ledger, prepare_host, run
        ledger.LOCK_PATH = Path({str(tmp_path / "lock")!r})
        run.SCRIPTS = Path({str(tmp_path / "scripts")!r})
        prepare_host.inspect = lambda suites: {{"tools": {{}}, "errors": [], "ready": True}}
        sys.exit(run.main(["--suite", {SUITE!r}, "--out-dir", {str(tmp_path / "out")!r}]))
    """)
    with subprocess.Popen([sys.executable, "-B", "-c", main], env=ledger.clean_env()) as process:
        wait_until(lambda: marker.exists() and marker.read_text())
        process.send_signal(signum)
        assert process.wait(10) == 128 + signum
    pid = int(marker.read_text())
    wait_until(lambda: not is_running(pid))
    assert lock_is_free()


def test_ignored_hangup_stays_ignored(programs, tmp_path, monkeypatch):
    handlers = []
    monkeypatch.setattr(run, "execute", lambda _args: handlers.append(signal.getsignal(signal.SIGHUP)) or 0)
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        assert run.main([]) == 0 and handlers == [signal.SIG_IGN]
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


# Repository rules

# The patterns must not match their own source text.
FORBIDDEN = {
    "private path": r"/ro[o]t/|/scratc[h]/|worktree[s]-",
    "private address": r"\b(10\.\d{1,3}|192\.168|172\.(1[6-9]|2\d|3[01]))(\.\d{1,3}){2}\b",
    "ticket identifier": r"\bU[QF]\d",
    "promotional word": r"(?i)industria[l]|harde[n]|production[-]grade",
    "non-ASCII text": r"[^\x00-\x7F]",
}


def test_files_follow_repository_rules():
    ignored = {"target", "out", "artifacts", "__pycache__", ".pytest_cache"}
    paths = [
        path for path in ledger.ROOT.rglob("*")
        if path.is_file() and not ignored & set(path.relative_to(ledger.ROOT).parts)
    ]
    assert Path(__file__).resolve() in paths and not [path for path in paths if path.suffix == ".sh"]
    # Fuzz seeds can contain arbitrary bytes; Cargo.lock is tool-generated.
    for path in (path for path in paths if "corpus" not in path.parts and path.name != "Cargo.lock"):
        text = path.read_text(encoding="utf-8")
        assert len(text.splitlines()) <= 800, path
        for name, pattern in FORBIDDEN.items():
            assert not (match := re.search(pattern, text)), f"{path}: {name}: {match[0]!r}"
