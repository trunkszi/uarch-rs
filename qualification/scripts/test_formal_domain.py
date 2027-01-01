"""Offline unit tests for formal_fuzz_san and domain_isa_matrix qualification suites.

No cargo builds, fuzzing runs, Miri, ASan, or TSan processes are spawned.
"""
import json
import types
from pathlib import Path

import ledger
import prepare_host
import pytest
import run_domain_isa_matrix as domain_suite
import run_formal_fuzz_san as formal_suite

SPECS = ledger.check_specs()


@pytest.fixture(autouse=True)
def isolated_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "LOCK_PATH", tmp_path / "lock")
    monkeypatch.delenv("QUAL_LOCK_HELD", raising=False)


# LibFuzzer output parsing


def test_parse_libfuzzer_done_summary():
    log = (
        "INFO: Running with entropic power schedule\n"
        "#1048576\tpulse  cov: 55 ft: 83 corp: 17/244b lim: 4096 exec/s: 524288 rss: 134Mb\n"
        "#1551555\tDONE   cov: 55 ft: 83 corp: 17/244b lim: 4096 exec/s: 155155 rss: 180Mb\n"
        "Done 1551555 runs in 10 second(s)\n"
    )
    assert formal_suite.parse_libfuzzer_output(log, 0) == {
        "runs": 1551555,
        "seconds": 10,
        "crashes": 0,
    }


def test_parse_libfuzzer_fallback_runs_and_crash_detection(tmp_path):
    log = "#42000\tDONE cov: 12\nstat::number_of_executed_units: 42000\n"
    assert formal_suite.parse_libfuzzer_output(log, 0) == {
        "runs": 42000,
        "seconds": 0,
        "crashes": 0,
    }

    crash_log = (
        "thread '<unnamed>' panicked at fuzz_targets/fuzz_fast_divisor.rs:19:5\n"
        "ERROR: libFuzzer: deadly signal\n"
        "SUMMARY: AddressSanitizer: SEGV\n"
    )
    parsed = formal_suite.parse_libfuzzer_output(crash_log, 77)
    assert parsed["crashes"] >= 3

    art_dir = tmp_path / "art"
    art_dir.mkdir()
    (art_dir / "crash-deadbeef").write_bytes(b"\x00\x01")
    assert formal_suite.parse_libfuzzer_output("Done 50 runs in 1 second(s)\n", 0, art_dir)["crashes"] == 1
    assert formal_suite.parse_libfuzzer_output("silent error\n", 1)["crashes"] == 1


# Miri and ASan cargo test output parsing


def test_parse_cargo_test_output_clean_and_defects():
    clean = (
        "running 21 tests\n"
        "test result: ok. 21 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
        "running 14 tests\n"
        "test result: ok. 14 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out\n"
    )
    assert formal_suite.parse_cargo_test_output(clean, 0) == {
        "passed": 35,
        "failed": 0,
        "ignored": 1,
        "ub_reports": 0,
        "sanitizer_reports": 0,
        "ok": True,
    }

    miri_ub = (
        "error: Undefined Behavior: attempting a read access using <1234>, "
        "but that tag does not exist in the borrow stack\n"
        "test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
    )
    parsed_ub = formal_suite.parse_cargo_test_output(miri_ub, 101)
    assert parsed_ub["ub_reports"] == 1 and parsed_ub["failed"] == 1 and not parsed_ub["ok"]

    asan_err = (
        "==1234==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x1\n"
        "SUMMARY: AddressSanitizer: heap-buffer-overflow\n"
    )
    parsed_asan = formal_suite.parse_cargo_test_output(asan_err, 1)
    assert parsed_asan["sanitizer_reports"] == 2 and not parsed_asan["ok"]


# TSan output parsing


def test_parse_tsan_output_clean_and_race():
    stdout = '{"threads":8,"entry_points":4,"iterations_per_thread":250,"checks":2000}\n'
    assert formal_suite.parse_tsan_output(stdout, "", 0) == {
        "threads": 8,
        "entry_points": 4,
        "data_races": 0,
    }

    race_stderr = (
        "WARNING: ThreadSanitizer: data race (pid=999)\n"
        "SUMMARY: ThreadSanitizer: data race main.rs:42\n"
    )
    raced = formal_suite.parse_tsan_output(stdout, race_stderr, 66)
    assert raced["threads"] == 8 and raced["entry_points"] == 4 and raced["data_races"] >= 2

    broken = formal_suite.parse_tsan_output("no json", "", 1)
    assert broken["data_races"] >= 1 and broken["threads"] == 0


# Negative controls: formal_fuzz_san


def test_formal_negative_control_gates():
    good = {"random_inputs": 10000, "x86_tiers": 4, "mismatches": 0}
    flipped = {"random_inputs": 10000, "x86_tiers": 4, "mismatches": 1}
    assert formal_suite.evaluate_oracle_gate(good, 0) is True
    assert formal_suite.evaluate_oracle_gate(flipped, 1) is False
    assert formal_suite.evaluate_oracle_gate(flipped, 0) is False
    assert formal_suite.evaluate_oracle_gate({"random_inputs": 10000, "x86_tiers": 3, "mismatches": 0}, 0) is False
    assert formal_suite.evaluate_oracle_gate(None, 0) is False

    assert formal_suite.evaluate_miri_ub_caught("error: Undefined Behavior: tag missing", 101) is True
    assert formal_suite.evaluate_miri_ub_caught("error: Undefined Behavior: tag missing", 0) is False
    assert formal_suite.evaluate_miri_ub_caught("compile error", 101) is False

    passed = formal_suite.evaluate_neg_oracle_miri(True, True, True)
    assert passed["violation"] == "oracle_or_miri_ub_defect_caught"
    assert passed["baseline_accepted"] == 1 and passed["mutants_rejected"] == 2

    partial = formal_suite.evaluate_neg_oracle_miri(True, True, False)
    assert partial["violation"] != "oracle_or_miri_ub_defect_caught"
    assert partial["mutants_rejected"] == 1

    bad_base = formal_suite.evaluate_neg_oracle_miri(False, True, True)
    assert bad_base["violation"] != "oracle_or_miri_ub_defect_caught"
    assert bad_base["baseline_accepted"] == 0


# AArch64 hwcap LLVM IR checker and truth table


VALID_AARCH64_IR = """
define noundef zeroext i1 @_RNvNtCs1234_12uarch_detect5hwcap13sve_supported() unnamed_addr #1 {
start:
  %_0.i = tail call noundef i64 @getauxval(i64 noundef 16) #35
  %_1 = and i64 %_0.i, 4194304
  %_0 = icmp ne i64 %_1, 0
  ret i1 %_0
}

define noundef zeroext i1 @_RNvNtCs1234_12uarch_detect5hwcap14neon_supported() unnamed_addr #1 {
start:
  %_0.i = tail call noundef i64 @getauxval(i64 noundef 16) #35
  %_1 = and i64 %_0.i, 2
  %_0 = icmp ne i64 %_1, 0
  ret i1 %_0
}

define noundef zeroext i1 @_RNvNtCs1234_12uarch_detect5hwcap14sve2_supported() unnamed_addr #1 {
start:
  %_0.i.i = tail call noundef i64 @getauxval(i64 noundef 16) #35
  %_1.i = and i64 %_0.i.i, 4194304
  %_0.i.not = icmp eq i64 %_1.i, 0
  br i1 %_0.i.not, label %bb5, label %bb2

bb2:
  %_0.i1 = tail call noundef i64 @getauxval(i64 noundef 26) #35
  %0 = and i64 %_0.i1, 2
  %extract.t = icmp ne i64 %0, 0
  br label %bb5

bb5:
  %_0.sroa.0.0.off0 = phi i1 [ %extract.t, %bb2 ], [ false, %start ]
  ret i1 %_0.sroa.0.0.off0
}
"""


def test_verify_aarch64_hwcap_ir_pass_and_mutants():
    passed, combos, mismatches, details = domain_suite.verify_aarch64_hwcap_ir(
        VALID_AARCH64_IR, {"target_arch": "x86_64", "neon": False, "sve": False, "sve2": False}
    )
    assert (passed, combos, mismatches) == (3, 8, 0)
    assert details == {"neon": True, "sve": True, "sve2": True}

    # Wrong bitmask on NEON.
    bad_neon = VALID_AARCH64_IR.replace("and i64 %_0.i, 2", "and i64 %_0.i, 4")
    p2, _, m2, d2 = domain_suite.verify_aarch64_hwcap_ir(bad_neon)
    assert p2 == 2 and m2 > 0 and d2["neon"] is False

    # Wrong bitmask on SVE breaks both SVE and SVE2.
    bad_sve = VALID_AARCH64_IR.replace("4194304", "1048576")
    p3, _, m3, d3 = domain_suite.verify_aarch64_hwcap_ir(bad_sve)
    assert p3 == 1 and m3 > 0 and d3["sve"] is False and d3["sve2"] is False

    # Inverted comparison polarity (icmp ne -> icmp eq) is caught by SSA execution.
    inv_neon = VALID_AARCH64_IR.replace("icmp ne i64 %_1, 0", "icmp eq i64 %_1, 0", 1)
    p4, _, m4, d4 = domain_suite.verify_aarch64_hwcap_ir(inv_neon)
    assert p4 == 2 and m4 > 0 and d4["sve"] is False

    # Wrong OR gating in sve2 (returning true when sve=0, sve2=1) is caught by SSA execution.
    or_sve2 = VALID_AARCH64_IR.replace("[ false, %start ]", "[ true, %start ]")
    p5, _, m5, d5 = domain_suite.verify_aarch64_hwcap_ir(or_sve2)
    assert p5 == 2 and m5 > 0 and d5["sve2"] is False

    # Host x86_64 reporting true is caught.
    _, _, m6, _ = domain_suite.verify_aarch64_hwcap_ir(
        VALID_AARCH64_IR, {"target_arch": "x86_64", "neon": True, "sve": False, "sve2": False}
    )
    assert m6 == 1


# Domain JSON, CPU lists, live affinity, and domain negative control


def test_parse_cpu_list_and_driver_json():
    assert domain_suite.parse_cpu_list("0") == [0]
    assert domain_suite.parse_cpu_list("0,1") == [0, 1]
    assert domain_suite.parse_cpu_list("0-2,4") == [0, 1, 2, 4]
    with pytest.raises(ValueError):
        domain_suite.parse_cpu_list("3-1")
    with pytest.raises(ValueError):
        domain_suite.parse_cpu_list("")

    assert domain_suite.parse_driver_json('noise line\n{"ok":1}\n') == {"ok": 1}
    with pytest.raises(ValueError):
        domain_suite.parse_driver_json("plain text without json")


def test_evaluate_live_domains_pass_and_reject():
    good_obs = [
        {
            "cpu_list": "0",
            "returncode": 0,
            "payload": {
                "affinity_cpus": [0],
                "evidence": "DirectSingleton",
                "degraded_to_scalar": False,
                "require_homogeneous_ok": True,
            },
        },
        {
            "cpu_list": "0,1",
            "returncode": 0,
            "payload": {
                "affinity_cpus": [0, 1],
                "evidence": "ProcCpuinfoCrossChecked",
                "degraded_to_scalar": False,
                "require_homogeneous_ok": True,
            },
        },
    ]
    assert domain_suite.evaluate_live_domains(good_obs, ["0", "0,1"]) == {
        "domains": 2,
        "unverified_domains": 0,
        "failures": 0,
    }

    bad_obs = [
        {
            "cpu_list": "0",
            "returncode": 0,
            "payload": {
                "affinity_cpus": [0],
                "evidence": "ProcCpuinfoCrossChecked",
                "degraded_to_scalar": False,
                "require_homogeneous_ok": True,
            },
        },
        {
            "cpu_list": "0,1",
            "returncode": 0,
            "payload": {
                "affinity_cpus": [0, 1],
                "evidence": "UnverifiedFallback",
                "degraded_to_scalar": True,
                "require_homogeneous_ok": False,
            },
        },
    ]
    res = domain_suite.evaluate_live_domains(bad_obs, ["0", "0,1"])
    assert res["domains"] == 2 and res["unverified_domains"] == 1 and res["failures"] == 2


def test_domain_negative_control_evaluator():
    ok = domain_suite.evaluate_neg_unverified_domain(True, 4, 1)
    assert ok["violation"] == "unverified_domain_rejected"
    assert ok["baseline_accepted"] == 1 and ok["mutants_rejected"] == 5

    # Escaping compile mutant must fail even when runtime mutants were rejected.
    no_compile = domain_suite.evaluate_neg_unverified_domain(True, 4, 0)
    assert no_compile["violation"] != "unverified_domain_rejected"

    escaped = domain_suite.evaluate_neg_unverified_domain(True, 0, 0)
    assert escaped["violation"] != "unverified_domain_rejected" and escaped["mutants_rejected"] == 0

    bad_base = domain_suite.evaluate_neg_unverified_domain(False, 4, 1)
    assert bad_base["violation"] != "unverified_domain_rejected" and bad_base["baseline_accepted"] == 0


# Fuzz crate structure & seed corpora


def test_fuzz_crate_and_seed_corpora_exist():
    fuzz_root = ledger.ROOT / "fuzz"
    cargo_toml = (fuzz_root / "Cargo.toml").read_text(encoding="utf-8")
    assert "[workspace]" in cargo_toml
    assert 'edition = "2024"' in cargo_toml
    assert 'resolver = "3"' in cargo_toml
    assert (fuzz_root / "Cargo.lock").is_file()
    for target in formal_suite.FUZZ_TARGETS:
        assert f'name = "{target}"' in cargo_toml
        assert (fuzz_root / "fuzz_targets" / f"{target}.rs").is_file()
        seeds = [p for p in (fuzz_root / "corpus" / target).iterdir() if p.is_file()]
        assert len(seeds) >= 3, f"{target} needs at least 3 seeds"


# Offline end-to-end suite runner reconciliation (mocked subprocesses)


@pytest.mark.parametrize("mode", ledger.MODES)
def test_formal_suite_main_offline_reconciles(tmp_path, monkeypatch, mode):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    monkeypatch.setattr(ledger, "build_driver", lambda *_a, **_k: fake_bin)

    def fake_run(argv, **_kwargs):
        cmd = [str(part) for part in argv]
        if "oracle_driver" in cmd[0]:
            if "--inject-bit-flip" in cmd:
                out = json.dumps({"random_inputs": 10000, "x86_tiers": 4, "mismatches": 1}) + "\n"
                return types.SimpleNamespace(returncode=1, stdout=out, stderr="")
            inputs = int(cmd[cmd.index("--inputs") + 1])
            out = json.dumps({"random_inputs": inputs, "x86_tiers": 4, "mismatches": 0}) + "\n"
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
        if "fuzz" in cmd:
            secs = 10 if mode == "quick" else 65
            runs = 2000 if mode == "quick" else 20000
            return types.SimpleNamespace(returncode=0, stdout="", stderr=f"Done {runs} runs in {secs} second(s)\n")
        if "miri" in cmd:
            if any("miri_ub_mutant" in part for part in cmd):
                return types.SimpleNamespace(
                    returncode=101, stdout="", stderr="error: Undefined Behavior: tag invalidated\n"
                )
            return types.SimpleNamespace(
                returncode=0,
                stdout="test result: ok. 12 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n",
                stderr="",
            )
        if "test" in cmd:
            return types.SimpleNamespace(
                returncode=0,
                stdout="test result: ok. 45 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n",
                stderr="",
            )
        if "run" in cmd:
            out = json.dumps({"threads": 8, "entry_points": 4, "iterations_per_thread": 250, "checks": 2000}) + "\n"
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(formal_suite, "_run_cmd", fake_run)
    out_dir = tmp_path / f"formal_{mode}"
    assert formal_suite.main(["--mode", mode, "--out-dir", str(out_dir)]) == 0
    rows = ledger.read_ledger(out_dir / ledger.RESULTS)
    assert ledger.reconcile(rows, formal_suite.SUITE, mode, SPECS[formal_suite.SUITE]) == []


@pytest.mark.parametrize("mode", ledger.MODES)
def test_domain_suite_main_offline_reconciles(tmp_path, monkeypatch, mode):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    monkeypatch.setattr(ledger, "build_driver", lambda *_a, **_k: fake_bin)
    monkeypatch.setattr(prepare_host, "find_tool", lambda name, _pat: (Path(f"/usr/bin/{name}"), "util-linux"))

    def fake_run(argv, **_kwargs):
        cmd = [str(part) for part in argv]
        if "--mode" in cmd:
            sub = cmd[cmd.index("--mode") + 1]
            if sub == "fsm":
                out = json.dumps({
                    "evidence_kinds": 4,
                    "flag_aliases": 5,
                    "rejected_records": 28,
                    "affinity_changes_rejected": 6,
                    "failures": 0,
                })
                return types.SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
            if sub == "quirks":
                out = json.dumps({"downclocking_models": 8, "combinations": 150, "mismatches": 0})
                return types.SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
            if sub == "live":
                cpu_list = cmd[cmd.index("-c") + 1]
                cpus = domain_suite.parse_cpu_list(cpu_list)
                ev = "DirectSingleton" if len(cpus) == 1 else "ProcCpuinfoCrossChecked"
                out = json.dumps({
                    "affinity_cpus": cpus,
                    "evidence": ev,
                    "degraded_to_scalar": False,
                    "require_homogeneous_ok": True,
                })
                return types.SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
            if sub == "hwcap":
                out = json.dumps({"target_arch": "x86_64", "neon": False, "sve": False, "sve2": False})
                return types.SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
            if sub == "neg_unverified":
                out = json.dumps({"baseline_accepted": 1, "mutants_rejected": 4})
                return types.SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
        if "rustc" in cmd:
            emit_arg = next(part for part in cmd if part.startswith("--emit=llvm-ir="))
            Path(emit_arg.split("=", 2)[2]).write_text(VALID_AARCH64_IR, encoding="utf-8")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if "check" in cmd:
            return types.SimpleNamespace(returncode=101, stdout="", stderr="error[E0277]: Tier::from not implemented\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(domain_suite, "_run_cmd", fake_run)
    out_dir = tmp_path / f"domain_{mode}"
    assert domain_suite.main(["--mode", mode, "--out-dir", str(out_dir)]) == 0
    rows = ledger.read_ledger(out_dir / ledger.RESULTS)
    assert ledger.reconcile(rows, domain_suite.SUITE, mode, SPECS[domain_suite.SUITE]) == []
