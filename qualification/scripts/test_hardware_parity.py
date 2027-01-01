"""Offline deterministic tests for Pillars 5 (coherence_c2c_tma) and 6 (gem5_o3_and_parity)."""
import json
import subprocess
from unittest.mock import Mock

import pytest

import compare_cross_lang as parity
import ledger
import run_coherence_c2c_tma as hw
import run_gem5_o3_and_parity as o3


def test_allocator_symbols():
    valid = (
        "__rust_alloc T 0000000000001000 0000000000000020\n"
        "mi_malloc_aligned T 0000000000002000 0000000000000040\n"
        "mi_free T 0000000000003000 0000000000000030\n"
    )
    hw.verify_allocator_symbols(valid)
    mangled = valid.replace("__rust_alloc", "_RNvCs1234___rust_alloc").replace("mi_malloc_aligned", "mi_malloc")
    hw.verify_allocator_symbols(mangled)
    for bad in (
        valid.replace("__rust_alloc T", "__rust_alloc U"),
        valid.replace("mi_malloc_aligned", "malloc"),
        valid.replace("mi_free", "free"),
        "",
    ):
        with pytest.raises(ValueError, match="missing defined"):
            hw.verify_allocator_symbols(bad)


def test_hitm():
    report = "  Load Local HITM : 4\n  Load Remote HITM : 15\n  Load Remote HIT : 11\n"
    assert hw.hitm(report) == 19
    for text in ("", report + report, report.replace("15", "-1")):
        with pytest.raises(ValueError):
            hw.hitm(text)


def test_isolation_and_isolated():
    metrics = hw.isolation({"hitm": 2, "ops_per_sec": 300.0}, {"hitm": 40, "ops_per_sec": 100.0})
    assert metrics == {"packed_hitm": 40, "isolated_hitm_ratio": 0.05, "isolated_throughput_gain": 3.0}
    assert hw.isolated(metrics)
    assert not hw.isolated({**metrics, "packed_hitm": 0})
    assert not hw.isolated({**metrics, "isolated_hitm_ratio": 0.11})
    assert not hw.isolated({**metrics, "isolated_throughput_gain": 1.49})


def test_layouts(monkeypatch, tmp_path):
    ctx = ledger.RunContext("quick", tmp_path, True, ledger.check_specs()[hw.SUITE]["parameters"])
    monkeypatch.setattr(hw, "cores", lambda: [1, 4])
    monkeypatch.setattr(hw.prepare_host, "find_tool", lambda *_: ("perf", "sample"))

    checksum = 80_000_000

    def perf(*cmd):
        if "record" in cmd:
            layout = cmd[cmd.index("--c2c") + 1]
            spacing = int(layout.split("_")[-1])
            return json.dumps(dict(layout=layout, spacing=spacing, iters=40_000_000, checksum=checksum, ops_per_sec=spacing))
        hitm_count = 20 if "packed_8" in str(cmd) else 1
        return f"Load Local HITM : 0\nLoad Remote HITM : {hitm_count}\n"

    mocked = Mock(side_effect=perf)
    monkeypatch.setattr(hw, "invoke", mocked)
    result = hw.coherence(ctx, "driver")
    assert mocked.call_count == 12
    assert result["layouts"] == 3 and result["packed_hitm"] == 40
    assert result["isolated_hitm_ratio"] == 0.05 and result["isolated_throughput_gain"] == 16
    assert result["measurements"]["cache_aligned_64"]["hitm"] == 2
    checksum -= 1
    with pytest.raises(ValueError):
        hw.coherence(ctx, "driver")


def test_fit_and_ratio():
    assert hw.fit([1, 5, 9], [5, 13, 21]) == (2, 1, 0)
    slope, r2, drift = hw.fit([1, 5, 9], [5, 13, 25])
    assert slope == 2.5 and r2 < 0.999 and drift == 0.5
    for bad_x, bad_y in (([1, 1, 1], [0, 1, 2]), ([1, 5], [2, 10]), ([1, 5, 9], [5, 5, 10])):
        with pytest.raises(ValueError):
            hw.fit(bad_x, bad_y)
    assert hw.ratio([({"median": n}, {"median": 10}) for n in (9, 5, 12)]) == 0.9


def sample_points(width=8):
    return [
        dict(
            n=n, cycles=n * 4, branches=n, instructions=n * 3, misses=1, active=0.999, allocs=0,
            checksum=n, slot_width=width, raw_cycles=n * 5, retired=n * 8, dispatched=n * 15,
            frontend=n * 5, backend=n * (width * 5 - 25), smt=n * 5,
        )
        for n in (1000, 5000, 9000)
    ]


def test_analyze_pmu():
    rows = sample_points()
    result = hw.analyze([rows])
    assert result["cycles_per_op"] == 4 and result["branch_misses_per_op"] == 0.001
    assert result["tma_sum_percent"] == 100 and result["min_active_ratio"] == 0.999
    assert result["slot_percent"] == dict(retiring=25, bad_speculation=12.5, frontend=12.5, backend=37.5, smt=12.5)
    assert hw.analyze([sample_points(6)])["tma_sum_percent"] == 100
    slow = [dict(r, cycles=r["n"] * 7) for r in rows]
    noisy = [rows[0], rows[1], slow[2]]
    robust = hw.analyze([rows, rows, noisy, slow, slow])
    assert robust["r_squared"] == 1 and robust["slope_drift"] == 0
    assert robust["trial_fits"][2][2] > 0.05
    rows[1]["n"] += 1
    with pytest.raises(ValueError):
        hw.analyze([rows])


def validate_pmu(samples):
    spec = ledger.check_specs()[hw.SUITE]
    ctx = ledger.RunContext("quick", None, True, spec["parameters"])
    return ledger._run_case(
        ctx,
        spec,
        f"{hw.SUITE}.pmu_3pt_branchless_tma",
        lambda _: dict(points=3, probes=2, **hw.analyze(samples)),
    )


@pytest.mark.parametrize("key", ["frontend", "backend", "smt"])
@pytest.mark.parametrize("factor", [0, 5])
def test_slot_accounting(key, factor):
    rows = sample_points()
    assert validate_pmu([rows])["status"] == "PASS"
    for row in rows:
        row[key] *= factor
    result = validate_pmu([rows])
    assert result["status"] == "FAIL" and "tma_sum_percent" in result["error"]
    assert not 99 <= result["metrics"]["tma_sum_percent"] <= 101


@pytest.mark.parametrize("key,value,metric", [("allocs", 1, "heap_allocations"), ("active", 0.95, "min_active_ratio")])
def test_one_bad_point(key, value, metric):
    trials = [sample_points(), sample_points(), sample_points()]
    trials[1][1][key] = value
    result = validate_pmu(trials)
    assert result["metrics"][metric] == value and result["status"] == "FAIL" and metric in result["error"]


def test_abba_checks_oracle_and_allocs(monkeypatch, tmp_path):
    ctx = ledger.RunContext("quick", tmp_path, True, ledger.check_specs()[hw.SUITE]["parameters"])
    monkeypatch.setattr(hw, "quiet_core", lambda: 2)
    pair = [
        dict(kind="cand", median=2.0, p99=2.5, p999=3.0, branch_misses_per_op=0.0001, checksum=42, allocs=0),
        dict(kind="base", median=8.0, p99=9.0, p999=10.0, branch_misses_per_op=0.49, checksum=42, allocs=0),
    ]
    monkeypatch.setattr(hw, "records", lambda *_args: [dict(p) for p in pair])
    out = hw.abba(ctx, "driver")
    assert out["trials"] == 1 and out["divisor_median_ratio"] == 0.25 and out["select_median_ratio"] == 0.25
    bad_checksum = [dict(pair[0]), dict(pair[1], checksum=43)]
    monkeypatch.setattr(hw, "records", lambda *_args: bad_checksum)
    with pytest.raises(ValueError, match="oracle or allocation"):
        hw.abba(ctx, "driver")
    bad_alloc = [dict(pair[0], allocs=1), dict(pair[1])]
    monkeypatch.setattr(hw, "records", lambda *_args: bad_alloc)
    with pytest.raises(ValueError, match="oracle or allocation"):
        hw.abba(ctx, "driver")


def test_controls():
    data = {
        "packed_8": dict(ops_per_sec=10, hitm=10, trials=[dict(hitm=6, ops_per_sec=9), dict(hitm=4, ops_per_sec=11)]),
        "cache_aligned_64": dict(ops_per_sec=18, hitm=1),
        "isolated_128": dict(ops_per_sec=20, hitm=1),
    }
    result = hw.controls(0.001, 0.4, data)
    assert result["baseline_accepted"] == 1 and result["mutants_rejected"] == 2
    assert result["violation"] == "branch_miss_and_hitm_regression_caught"
    assert result["mutant_isolation"]["isolated_hitm_ratio"] == 1.5
    assert result["mutant_isolation"]["isolated_throughput_gain"] == 9 / 11
    assert "cache_aligned_64_vs_packed" in result
    for clean, mutant in ((0.01, 0.4), (0.001, 0.005)):
        with pytest.raises(ValueError):
            hw.controls(clean, mutant, data)
    for bad_trials in (
        [dict(hitm=0, ops_per_sec=10), dict(hitm=40, ops_per_sec=10)],
        [dict(hitm=40, ops_per_sec=100), dict(hitm=0, ops_per_sec=10)],
        [dict(hitm=1, ops_per_sec=9), dict(hitm=40, ops_per_sec=11)],
    ):
        bad = {**data, "packed_8": {**data["packed_8"], "trials": bad_trials}}
        with pytest.raises(ValueError):
            hw.controls(0.001, 0.4, bad)
    data["packed_8"]["hitm"] = 0
    with pytest.raises(ValueError):
        hw.controls(0.001, 0.4, data)


def gem5_point(n):
    vals = [4 * n, 0, n, 2 * n, n, 0, 0, 2]
    text = "".join(f"system.cpu.{key} {v} # units\n" for key, v in zip(o3.COUNTERS, vals))
    return dict(n=n, checksum=n, native=n, **o3.stats(text))


def test_o3_stats_checksum_and_gate():
    probe = o3.RUST_PROBES[0]
    assert o3.checksum(f"UARCH_GEM5 probe={probe} n=000512 checksum=003", probe, 512) == 3
    with pytest.raises(ValueError):
        o3.checksum(f"UARCH_GEM5 probe={probe} n=000512 checksum=003", "other", 512)
    with pytest.raises(ValueError):
        o3.stats("system.cpu.numCycles 2")
    pts = [gem5_point(i) for i in (512, 2560, 4608)]
    result = o3.gate(pts, 6, probe)
    assert result["cycles"] == 4 and result["mem_order_violations"] == 0
    assert abs(result["rename_slot_sum_percent"] - (100 * (1 + 1 + 6) / 24)) < 1e-9
    for p in o3.RUST_PROBES:
        assert o3.rust_reference_checksum(p, 17) >= 0
    # Bounded setup memory-order jitter (-2..0) is tolerated without masking positive violations.
    jittered = [dict(pts[0]), {**pts[1], "iew.memOrderViolationEvents": 1}, {**pts[2], "iew.memOrderViolationEvents": 1}]
    assert o3.gate(jittered, 6, probe)["mem_order_violations"] == 0
    for key in ("checksum", "numCycles", "iew.memOrderViolationEvents", "commit.branchMispredicts", "rename.renamedInsts"):
        with pytest.raises(ValueError):
            o3.gate([*pts[:2], {**pts[-1], key: 999_999}], 6, probe)


def test_o3_negative_catches_checksum_and_branch(tmp_path):
    ctx = ledger.RunContext("quick", tmp_path, True, {})
    pts = [gem5_point(i) for i in (512, 2560, 4608)]
    table = {"o3-w6-rob320": {"flow_select_register_cmp_u64": dict(points=pts, width=6)}}
    target = tmp_path / "rust/measurements.json"
    target.parent.mkdir()
    target.write_text(json.dumps(table), encoding="utf-8")
    assert o3.negative(ctx) == dict(
        baseline_accepted=1,
        mutants_rejected=2,
        violation="gem5_oracle_or_branch_gate_caught",
    )
    pts[0]["checksum"] ^= 1
    target.write_text(json.dumps(table), encoding="utf-8")
    with pytest.raises(ValueError, match="checksum mismatch"):
        o3.negative(ctx)


def test_cross_language_compare_and_render():
    params = ledger.check_specs()[o3.SUITE]["parameters"]

    def measurements():
        return {
            name: dict(
                instructions=3,
                mca_rthroughput={"znver4": 1.0, "znver5": 2.0},
                gem5_cycles_per_op={"o3-w6-rob320": 5.0, "o3-w8-rob448": 6.0},
                pmu_cycles_per_op=3.0,
            )
            for name in params["cross_language_probes"]
        }

    rust, cpp = measurements(), measurements()
    result = parity.compare(params, rust, cpp, ["o3-w6-rob320", "o3-w8-rob448"])
    assert result["metrics"] == dict(pairs=13, shared_runtime_pairs=9, dimensions=4, missing=0, failed_pairs=0)
    rendered = parity.render(result)
    # 4 non-shared probes * 2 runtime dimensions * 2 table columns = 16 unsupported cells.
    assert rendered.count(parity.UNSUPPORTED) == 16
    assert "fast_divisor_u64_rem" in rendered and "x86_v3_gather" in rendered
    del rust["x86_v3_gather"]["mca_rthroughput"]["znver5"]
    del cpp["bitword_low_matches"]["gem5_cycles_per_op"]["o3-w8-rob448"]
    rust["bitword_high_matches"]["pmu_cycles_per_op"] = 0
    failed = parity.compare(params, rust, cpp, ["o3-w6-rob320", "o3-w8-rob448"])
    assert failed["metrics"]["failed_pairs"] == 3 and failed["metrics"]["missing"] == 2


def test_perf_native_and_interleaved(monkeypatch):
    monkeypatch.setattr(parity.prepare_host, "find_tool", lambda *_: ("perf", "perf version 6.8"))
    monkeypatch.setattr(
        subprocess,
        "run",
        Mock(
            return_value=subprocess.CompletedProcess(
                [], 0, "UARCH_GEM5 probe=test n=1000000 checksum=3", "100;;cycles:u;1;72.4;"
            )
        ),
    )
    with pytest.raises(ValueError):
        parity.native_cycles("guest", "test", 1, {})

    calls = []

    def fake_run(cmd, **_kwargs):
        guest = cmd[cmd.index("--") + 1]
        n = int(cmd[cmd.index("--iterations") + 1])
        calls.append((guest, n))
        cycles = n * (4 if guest == "rust_guest" else 5)
        return subprocess.CompletedProcess(
            cmd, 0, f"UARCH_GEM5 probe=test n={n:010} checksum=7", f"{cycles};;cycles:u;100;100.00;"
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    r_ev, c_ev = {}, {}
    r_cpo, c_cpo = parity.interleaved_native_cycles("rust_guest", "cpp_guest", "test", 2, r_ev, c_ev)
    assert r_cpo == 4.0 and c_cpo == 5.0
    assert calls == [
        ("rust_guest", 1_000_000), ("cpp_guest", 1_000_000),
        ("rust_guest", 5_000_000), ("cpp_guest", 5_000_000),
        ("rust_guest", 9_000_000), ("cpp_guest", 9_000_000),
    ]


def test_disassemble_multiple_returns_and_duplicates(monkeypatch):
    monkeypatch.setattr(parity.prepare_host, "find_tool", lambda *_: ("llvm-objdump", "LLVM version 23.0"))
    sample = """0000000000000000 <probe>:
  0: je 0x3 <probe+0x3>
  2: retq
  3: xorl %eax, %eax
  5: retq
  6: nopw 0x0(%rax)
0000000000000008 <next>:
  8: retq
"""
    monkeypatch.setattr(parity, "output", Mock(return_value=sample))
    assert parity.disassemble(["probe.o"], ["probe"])["probe"] == ["je .Lexit", "retq", "xorl %eax, %eax", "retq"]
    with pytest.raises(ValueError, match="duplicate symbol"):
        parity.disassemble(["a.o", "b.o"], ["probe"])
