"""Measure cache sharing, AMD Zen raw pipeline slots, and interleaved arithmetic/select trials."""
import functools
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import ledger
import prepare_host

SUITE = "coherence_c2c_tma"
LIMIT = 0.005


def cores():
    groups = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        siblings = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list").read_text().strip()
        groups.setdefault(siblings, cpu)
    if len(groups) < 2:
        raise RuntimeError("need two physical cores")
    return list(groups.values())


@functools.cache
def quiet_core():
    def busy():
        rows = [line.split() for line in Path("/proc/stat").read_text().splitlines() if re.match(r"cpu\d+ ", line)]
        return {int(row[0][3:]): sum(int(row[i]) for i in (1, 2, 3, 6, 7, 8)) for row in rows}

    before = busy()
    time.sleep(0.25)
    after = busy()

    def score(cpu):
        path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings")
        mask = int(path.read_text().replace(",", ""), 16)
        return sum(after[i] - before[i] for i in after if mask & (1 << i)), -cpu

    return min(cores(), key=score)


def fit(x, y):
    if len(x) != 3 or len(y) != 3 or not x[0] < x[1] < x[2] or not y[0] < y[1] < y[2]:
        raise ValueError("need three increasing measurements")
    mean_x, mean_y = statistics.mean(x), statistics.mean(y)
    xx = sum((i - mean_x) ** 2 for i in x)
    yy = sum((j - mean_y) ** 2 for j in y)
    xy = sum((i - mean_x) * (j - mean_y) for i, j in zip(x, y))
    slopes = [(y[k + 1] - y[k]) / (x[k + 1] - x[k]) for k in range(2)]
    return xy / xx, xy ** 2 / (xx * yy), abs(slopes[1] / slopes[0] - 1)


def invoke(*cmd):
    return subprocess.check_output(
        [str(part) for part in cmd],
        text=True,
        timeout=180,
        stdin=subprocess.DEVNULL,
        env=ledger.clean_env({"LC_ALL": "C"}),
    )


def records(driver, *args):
    return [json.loads(line) for line in invoke(driver, *map(str, args)).splitlines() if line.strip()]


def verify_allocator_symbols(symbols):
    """Verify POSIX-format nm symbols match uarch_audit::allocator::verify_symbols."""
    names = []
    for line in symbols.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] in ("T", "t", "W", "w"):
            names.append(fields[0])
    has_rust_alloc = any(n == "__rust_alloc" or (n.startswith("_R") and n.endswith("___rust_alloc")) for n in names)
    has_mi_malloc = any(n in ("mi_malloc", "mi_malloc_aligned") for n in names)
    has_mi_free = "mi_free" in names
    if not (has_rust_alloc and has_mi_malloc and has_mi_free):
        raise ValueError("missing defined __rust_alloc, mi_malloc[_aligned] or mi_free")


def verify_driver_allocator(driver):
    nm = prepare_host.find_tool("llvm-nm", r"LLVM version 23\.")[0]
    verify_allocator_symbols(invoke(nm, "--defined-only", "--format=posix", driver))


def hitm(report):
    counts = []
    for locality in ("Local", "Remote"):
        values = re.findall(rf"(?m)^\s*Load {locality} HITM\s*:\s*(\d+)\s*$", report)
        if len(values) != 1:
            raise ValueError(f"missing or ambiguous {locality} HITM")
        counts.append(int(values[0]))
    return sum(counts)


def isolation(candidate, packed):
    ratio = candidate["hitm"] / max(1, packed["hitm"])
    speedup = candidate["ops_per_sec"] / packed["ops_per_sec"]
    return dict(packed_hitm=packed["hitm"], isolated_hitm_ratio=ratio, isolated_throughput_gain=speedup)


def isolated(metrics):
    return (
        metrics["packed_hitm"] >= 1
        and metrics["isolated_hitm_ratio"] <= 0.1
        and metrics["isolated_throughput_gain"] >= 1.5
    )


def coherence(ctx, driver):
    physical = cores()
    perf = prepare_host.find_tool("perf", "^perf version")[0]
    n = 40_000_000 if ctx.mode == "quick" else 120_000_000
    layouts = ctx.parameters["layouts"]
    measurements = {key: [] for key in layouts}
    for i, layout in enumerate(layouts + layouts[::-1]):
        path = ctx.out_dir / f"{i}-{layout}.data"
        path.unlink(missing_ok=True)
        out = invoke(
            perf, "c2c", "record", "-o", path, "--",
            driver, "--c2c", layout, "--iters", str(n),
            "--core0", str(physical[0]), "--core1", str(physical[-1]),
        )
        row = json.loads(out)
        report = invoke(perf, "c2c", "report", "-i", path, "--stdio")
        ledger.write_text(path.with_suffix(".txt"), report)
        if row["checksum"] != 2 * n or row["spacing"] != int(layout.split("_")[-1]) or row["layout"] != layout:
            raise ValueError(row)
        measurements[layout].append(dict(row, hitm=hitm(report)))
    data = {
        key: dict(
            trials=values,
            hitm=sum(r["hitm"] for r in values),
            ops_per_sec=statistics.mean(r["ops_per_sec"] for r in values),
        )
        for key, values in measurements.items()
    }
    ledger.write_text(ctx.out_dir / "sharing.json", json.dumps(measurements, indent=2))
    return dict(
        layouts=len(data),
        measurements=data,
        cores=[physical[0], physical[-1]],
        **isolation(data["isolated_128"], data["packed_8"]),
    )


def analyze(samples):
    if not samples or any(len(s) != 3 for s in samples):
        raise ValueError("incomplete PMU samples")
    rows = list(zip(*samples))
    points = [group[0]["n"] for group in rows]
    if any([r["n"] for r in trial] != points for trial in samples) or points != [points[0] * i for i in (1, 5, 9)]:
        raise ValueError("misaligned points")
    if any(len({r["checksum"] for r in group}) != 1 for group in rows):
        raise ValueError("checksum drift")
    medians = [{key: statistics.median(row[key] for row in group) for key in group[0]} for group in rows]
    # Independent point medians can splice different SMT contention regimes into a single series.
    fits = [fit(points, [r["cycles"] for r in trial]) for trial in samples]
    cycles, r2, drift = map(statistics.median, zip(*fits))

    width, = {r["slot_width"] for trial in samples for r in trial}
    if width not in (6, 8):
        raise ValueError("unsupported slot width")

    # Pool synchronized deltas. Independent event medians can break slot conservation.
    def delta(key):
        return statistics.mean(t[-1][key] - t[0][key] for t in samples) / (points[-1] - points[0])

    if min(delta(k) for k in ("branches", "instructions", "retired", "dispatched", "raw_cycles", "cycles")) <= 0:
        raise ValueError("inactive PMU events")
    capacity = width * delta("raw_cycles")
    retiring = 100 * delta("retired") / (width * delta("cycles"))
    dispatched = 100 * delta("dispatched") / capacity
    shares = {k: 100 * delta(k) / capacity for k in ("frontend", "backend", "smt")}
    total = dispatched + sum(shares.values())
    shares.update(retiring=retiring, bad_speculation=max(0.0, dispatched - retiring))
    return dict(
        trial_fits=fits,
        cycles_per_op=cycles,
        r_squared=r2,
        slope_drift=drift,
        tma_sum_percent=total,
        slot_width=width,
        slot_percent=shares,
        branch_misses_per_op=max(r["misses"] / r["n"] for r in medians),
        min_active_ratio=min(r["active"] for trial in samples for r in trial),
        heap_allocations=sum(r["allocs"] for trial in samples for r in trial),
    )


def profile(ctx, driver, core):
    dest = Path(tempfile.mkdtemp(prefix="uprof-", dir=ctx.out_dir))
    work = ["taskset", "-c", core, str(driver), "--profile", "--iters", "400000000", "--core", core]
    for name, options in (
        ("AMDuProfCLI", ["collect", "--config", "assess_ext", "-o", str(dest / "assess")]),
        ("AMDuProfPcm", ["-m", "pipeline_util", "-c", f"core={core}", "-o", str(dest / "slots.csv"), "--"]),
    ):
        binary = prepare_host.find_tool(name)[0]
        with (dest / f"{name}.log").open("w", encoding="utf-8") as stream:
            subprocess.run(
                [str(binary), *options, *work],
                cwd=dest,
                stdout=stream,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=ledger.clean_env({"LC_ALL": "C"}),
                check=True,
                timeout=180,
            )
    if "data collection) completed" not in (dest / "AMDuProfCLI.log").read_text(encoding="utf-8"):
        raise ValueError("missing profiler data")
    slots = (dest / "slots.csv").read_text(encoding="utf-8").splitlines()
    if len(slots) < 2 or "Retiring" not in slots[-2] or not float(slots[-1].split(",")[0]) > 0:
        raise ValueError("missing pipeline metrics")
    return dest.name


def measure(ctx, driver, name):
    trials = [
        records(driver, "--pmu-3pt", name, "--base-n", 4_000_000, "--core", quiet_core())
        for _ in range(5 if ctx.mode == "quick" else 9)
    ]
    ledger.write_text(ctx.out_dir / f"{name}.json", json.dumps(trials, indent=2))
    return analyze(trials)


def pmu(ctx, driver):
    evidence = profile(ctx, driver, str(quiet_core()))
    data = {name: measure(ctx, driver, name) for name in ctx.parameters["branchless_probes"]}
    rows = list(data.values())
    return dict(
        core=quiet_core(),
        profile=evidence,
        points=3,
        probes=len(rows),
        measurements=data,
        heap_allocations=sum(r["heap_allocations"] for r in rows),
        tma_sum_percent=max((r["tma_sum_percent"] for r in rows), key=lambda v: abs(v - 100)),
        **{k: min(r[k] for r in rows) for k in ("r_squared", "min_active_ratio")},
        **{k: max(r[k] for r in rows) for k in ("branch_misses_per_op", "slope_drift")},
    )


def ratio(trials):
    return statistics.median(a["median"] / b["median"] for a, b in trials)


def abba(ctx, driver):
    count = 1 if ctx.mode == "quick" else 3
    data = {
        kind: [records(driver, f"--abba-{kind}", "--iters", 67_108_864, "--core", quiet_core()) for _ in range(count)]
        for kind in ("divisor", "select")
    }
    for trials in data.values():
        for pair in trials:
            if len(pair) != 2:
                raise ValueError(f"expected two ABBA rows, got {len(pair)}")
            cand, base = pair
            if cand["checksum"] != base["checksum"] or cand["allocs"] != 0 or base["allocs"] != 0:
                raise ValueError(f"ABBA oracle or allocation mismatch: {pair}")
    return dict(
        core=quiet_core(),
        trials=count,
        measurements=data,
        divisor_median_ratio=ratio(data["divisor"]),
        select_median_ratio=ratio(data["select"]),
        branch_misses_per_op=max(a["branch_misses_per_op"] for trials in data.values() for a, _ in trials),
    )


def controls(clean, mutant, data):
    packed = data["packed_8"]
    if not isolated(isolation(data["isolated_128"], packed)) or not 0 <= clean <= LIMIT:
        raise ValueError("clean baseline rejected")
    first, second = packed["trials"]
    if first["hitm"] < 1 or second["hitm"] < 1:
        raise ValueError("sharing mutant or baseline recorded zero HITM")
    comparison = isolation(first, second)
    if (
        not mutant > LIMIT
        or isolated(comparison)
        or comparison["packed_hitm"] < 1
        or comparison["isolated_hitm_ratio"] <= 0.1
        or comparison["isolated_throughput_gain"] >= 1.5
    ):
        raise ValueError("mutant survived")
    result = dict(
        baseline_accepted=1,
        mutants_rejected=2,
        violation="branch_miss_and_hitm_regression_caught",
        mutant_branch_misses_per_op=mutant,
        mutant_isolation=comparison,
    )
    if "cache_aligned_64" in data:
        result["cache_aligned_64_vs_packed"] = isolation(data["cache_aligned_64"], packed)
    return result


def main():
    cache = {}

    def driver_path():
        if "driver" not in cache:
            target_dir = ledger.ROOT / "target/drivers"
            # Emit direct PC-relative calls for #[no_mangle] uarch-probes symbols instead of GOT indirect calls.
            subprocess.run(
                [
                    "cargo", "+nightly", "rustc",
                    "--manifest-path", str(ledger.ROOT / "Cargo.toml"),
                    "--locked", "--release", "--bin", "c2c_tma_driver",
                    "--target-dir", str(target_dir),
                    "--", "-Z", "plt=yes",
                ],
                cwd=ledger.ROOT,
                env=ledger.build_env(target_dir),
                stdin=subprocess.DEVNULL,
                check=True,
            )
            binary = target_dir / "release/c2c_tma_driver"
            verify_driver_allocator(binary)
            cache["driver"] = binary
        return cache["driver"]

    def execute(ctx, fn):
        result = fn(ctx, driver_path())
        cache[fn] = result
        return result

    def negative(ctx):
        if pmu not in cache or coherence not in cache:
            raise RuntimeError("baseline coherence and PMU measurements are required for negative control")
        clean = cache[pmu]["measurements"]["flow_select_register_cmp_u64"]
        mutant = measure(ctx, driver_path(), "branchy_select_mutant")
        return controls(clean["branch_misses_per_op"], mutant["branch_misses_per_op"], cache[coherence]["measurements"])

    return ledger.suite_main(
        SUITE,
        {
            f"{SUITE}.c2c_isolated_vs_shared": lambda ctx: execute(ctx, coherence),
            f"{SUITE}.pmu_3pt_branchless_tma": lambda ctx: execute(ctx, pmu),
            f"{SUITE}.abba_mixed_divisor_and_select": lambda ctx: execute(ctx, abba),
            f"{SUITE}.neg_branchy_select_and_64b_sharing": negative,
        },
    )


if __name__ == "__main__":
    sys.exit(main())
