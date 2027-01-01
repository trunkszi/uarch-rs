"""Compare measured probe costs between uarch-rs and the pinned C++26 uarch reference."""
import argparse
import json
import math
import re
import subprocess
import sys
from pathlib import Path

import ledger
import prepare_host
from run_coherence_c2c_tma import quiet_core
from run_gem5_o3_and_parity import SUITE, build_rust_guest, checksum, output, simulate

UNSUPPORTED = "unsupported_in_pinned_reference"
NATIVE_ITERATIONS = (1_000_000, 5_000_000, 9_000_000)


def _clapp_include_dir(build_dir):
    """Locate existing clapp headers or create an out-of-tree stub for unused uarch_verify configure."""
    vcpkg_inc = Path.home() / ".vcpkg/packages/clapp_x64-linux-clang-glibc/include"
    if (vcpkg_inc / "clapp/clapp.hpp").is_file() and (vcpkg_inc / "clapp/config.hpp").is_file():
        return vcpkg_inc
    stub = Path(build_dir) / "_clapp_stub"
    (stub / "clapp").mkdir(parents=True, exist_ok=True)
    for header in ("clapp.hpp", "config.hpp"):
        path = stub / "clapp" / header
        if not path.is_file():
            path.write_text("#pragma once\n", encoding="utf-8")
    return stub


def cpp_build(cpp_root, commit):
    """Verify the C++ reference checkout and build uarch_probes + uarch_gem5_probe out of tree."""
    cpp_root = Path(cpp_root).resolve()
    if output("git", "rev-parse", "HEAD", cwd=cpp_root).strip() != commit or output("git", "status", "--porcelain", cwd=cpp_root):
        raise ValueError("C++ reference must be clean and pinned")
    build_dir = ledger.ROOT / "target/cpp-reference"
    build_dir.mkdir(parents=True, exist_ok=True)
    ccache_dir = build_dir / "ccache"
    ccache_dir.mkdir(parents=True, exist_ok=True)
    env = ledger.build_env(build_dir, {"CCACHE_DIR": str(ccache_dir), "CCACHE_TEMPDIR": str(build_dir / "tmp")})
    cmake = prepare_host.find_tool("cmake", r"^cmake version ([3-9]|\d\d)\.")[0]
    clapp_dir = _clapp_include_dir(build_dir)
    configure = [
        str(cmake),
        "-S", str(cpp_root),
        "-B", str(build_dir),
        "-G", "Ninja",
        f"-DCMAKE_TOOLCHAIN_FILE={cpp_root / 'cmake/toolchain/clang-glibc.cmake'}",
        "-DUARCH_TOOLCHAIN_NAME=clang-glibc",
        "-DCMAKE_BUILD_TYPE=Release",
        "-DUARCH_BUILD_TESTS=OFF",
        "-DUARCH_BUILD_EXAMPLES=OFF",
        "-DUARCH_BUILD_BENCHES=OFF",
        "-DUARCH_BUILD_TOOLS=ON",
        "-DUARCH_INSTALL_PACKAGE=OFF",
        "-DUARCH_AUTO_DOWNLOAD_TOOLCHAIN=OFF",
        f"-DUARCH_CLAPP_INCLUDE_DIR={clapp_dir}",
    ]
    subprocess.run(configure, env=env, stdin=subprocess.DEVNULL, check=True)
    subprocess.run(
        [
            str(cmake), "--build", str(build_dir),
            "--parallel", ledger.BUILD_JOBS,
            "--target", "uarch_probes", "uarch_gem5_probe",
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    objects = sorted((build_dir / "src/probes/CMakeFiles/uarch_probes.dir").rglob("*.cc.o"))
    guest = build_dir / "src/tools/uarch_gem5_probe"
    if not objects or not guest.is_file():
        raise ValueError(f"C++ build missing probe objects or guest under {build_dir}")
    if output("git", "status", "--porcelain", cwd=cpp_root):
        raise ValueError("C++ reference checkout was modified during build")
    return guest, objects


def disassemble(objects, names):
    tool = prepare_host.find_tool("llvm-objdump", r"LLVM version 23\.")[0]
    wanted = set(names)
    found = {}
    for obj in objects:
        current = None
        for line in output(tool, "-d", "--no-show-raw-insn", str(obj)).splitlines():
            if header := re.match(r"^[0-9a-f]+ <([^>]+)>:", line):
                current = header[1]
                if current in wanted:
                    if current in found:
                        raise ValueError(f"duplicate symbol {current}")
                    found[current] = []
            elif current in wanted and (ins := re.match(r"\s*[0-9a-f]+:\s+(.+)", line)):
                asm = ins[1].split("#")[0].strip()
                # MCA only needs the instruction form, not an ELF branch destination.
                asm = re.sub(r"^(j\w+|callq?)\s+0x\w+.*", r"\1 .Lexit", asm)
                found[current].append(asm)
    for instructions in found.values():
        while instructions and re.match(r"^(?:data16\s+|cs\s+)*nop", instructions[-1]):
            instructions.pop()
    return found


def static_metrics(objects, names):
    functions = disassemble(objects, names)
    tool = prepare_host.find_tool("llvm-mca", r"LLVM version 23\.")[0]
    result = {}
    for name in names:
        lines = functions.get(name)
        if not lines:
            raise ValueError(f"missing or empty symbol {name}")
        row = dict(instructions=len(lines), mca_rthroughput={})
        for cpu in ("znver4", "znver5"):
            report = output(tool, f"-mcpu={cpu}", input="\n".join(lines + [".Lexit:", ""]), stderr=subprocess.PIPE)
            match = re.search(r"Block RThroughput:\s+([\d.]+)", report)
            if not match:
                raise ValueError(f"missing llvm-mca Block RThroughput for {name}/{cpu}")
            row["mca_rthroughput"][cpu] = float(match[1])
        result[name] = row
    return result


def _perf_point(perf, guest, name, n, cpu):
    cmd = [
        "taskset", "-c", str(cpu), str(perf), "stat", "-x", ";", "-e", "cycles:u",
        "--", str(guest), "--probe", name, "--iterations", f"{n:010}",
    ]
    run = subprocess.run(
        cmd,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        env=ledger.clean_env({"LC_ALL": "C"}),
    )
    checksum(run.stdout, name, n)
    value, _, _, _, active, *_ = next(line.split(";") for line in run.stderr.splitlines() if ";cycles" in line)
    if float(active) < 99.0:
        raise ValueError(run.stderr)
    return int(value)


def native_cycles(guest, name, cpu, evidence):
    perf = prepare_host.find_tool("perf", "^perf version")[0]
    samples = [_perf_point(perf, guest, name, n, cpu) for n in NATIVE_ITERATIONS]
    if not samples[0] < samples[1] < samples[2]:
        raise ValueError(samples)
    evidence[name] = samples
    return (samples[2] - samples[0]) / (NATIVE_ITERATIONS[2] - NATIVE_ITERATIONS[0])


def interleaved_native_cycles(rust_guest, cpp_guest, name, cpu, rust_ev, cpp_ev):
    """Interleave Rust and C++ native perf stat points on the same core."""
    perf = prepare_host.find_tool("perf", "^perf version")[0]
    r_samples, c_samples = [], []
    for n in NATIVE_ITERATIONS:
        r_samples.append(_perf_point(perf, rust_guest, name, n, cpu))
        c_samples.append(_perf_point(perf, cpp_guest, name, n, cpu))
    if not r_samples[0] < r_samples[1] < r_samples[2] or not c_samples[0] < c_samples[1] < c_samples[2]:
        raise ValueError(f"non-increasing cycles for {name}: rust={r_samples} cpp={c_samples}")
    rust_ev[name] = r_samples
    cpp_ev[name] = c_samples
    span = NATIVE_ITERATIONS[2] - NATIVE_ITERATIONS[0]
    return (r_samples[2] - r_samples[0]) / span, (c_samples[2] - c_samples[0]) / span


def unsupported_reason(name):
    if name.startswith("x86_v3"):
        return "Requires x86-64-v3 BMI/VEX instructions outside the baseline gem5 guest subset"
    return "Present in Rust gem5 guest but absent from the pinned C++ uarch_gem5_probe baseline"


def compare(params, rust, cpp, profiles):
    names = params["cross_language_probes"]
    shared = params["cross_language_shared_runtime_probes"]
    dims = params["cross_language_dimensions"]
    metrics = dict(
        pairs=len(names),
        shared_runtime_pairs=len(shared),
        dimensions=len(dims),
        missing=0,
        failed_pairs=0,
    )
    rows = {}
    for name in names:
        row = {}
        failed = False
        for dim in dims:
            if name not in shared and dim in ("gem5_cycles_per_op", "pmu_cycles_per_op"):
                row[dim] = dict(status=UNSUPPORTED, reason=unsupported_reason(name))
                continue
            cells = {lang: table.get(name, {}).get(dim) for lang, table in (("rust", rust), ("cpp", cpp))}
            keys = {"mca_rthroughput": ["znver4", "znver5"], "gem5_cycles_per_op": profiles}.get(dim)
            for value in cells.values():
                values = [value] if keys is None else [value.get(k) if isinstance(value, dict) else None for k in keys]
                for number in values:
                    if number is None:
                        metrics["missing"] += 1
                    if type(number) not in (float, int) or not math.isfinite(number) or number <= 0:
                        failed = True
            row[dim] = cells
        metrics["failed_pairs"] += int(failed)
        rows[name] = row
    return dict(metrics=metrics, rows=rows, reference=params["reference_commit"])


def render(report):
    lines = [
        "# Probe comparison",
        "",
        "Each guest retains its own input distribution and loop overhead.",
        "Runtime cells outside the pinned intersection lack a C++ guest probe or baseline simulator BMI/VEX support.",
        "No relative speed threshold is specified. Both measurements must be finite and positive.",
        "",
        "| Probe | Metric | Rust | C++26 |",
        "|---|---|---|---|",
    ]
    for name, row in report["rows"].items():
        for metric, pair in row.items():
            values = [
                json.dumps(pair.get(lang), sort_keys=True)
                if lang in pair
                else f"{pair['status']} ({pair['reason']})"
                for lang in ("rust", "cpp")
            ]
            lines.append(f"| {name} | {metric} | {values[0]} | {values[1]} |")
    return "\n".join(lines) + "\n"


def _resolve_rust_artifacts(rust_arg):
    rust_dir = rust_arg if rust_arg.is_dir() else rust_arg.parent
    meta_path = rust_dir / "artifacts.json"
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        guest, rlib, obj = Path(meta["guest"]), Path(meta["rlib"]), Path(meta["obj"])
        if guest.is_file() and rlib.is_file() and obj.is_file():
            return guest, rlib, obj
    return build_rust_guest(ledger.REPOSITORY, ledger.ROOT / "target/gem5-guest")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("rust", "cpp", "out", "json-out"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args()
    params = ledger.check_specs()[SUITE]["parameters"]
    rust_meas_path = (args.rust / "measurements.json") if args.rust.is_dir() else args.rust
    rust_table = json.loads(rust_meas_path.read_text(encoding="utf-8"))
    mode = next(m for m, profiles in params["profiles"].items() if profiles.keys() == rust_table.keys())
    shared = params["cross_language_shared_runtime_probes"]
    names = params["cross_language_probes"]
    with ledger.heavy_lock():
        rust_guest, _rust_rlib, rust_obj = _resolve_rust_artifacts(args.rust.resolve())
        cpp_root = args.cpp.resolve()
        cpp_guest, cpp_objects = cpp_build(cpp_root, params["reference_commit"])
        cpp_table = simulate(cpp_root, cpp_guest, args.out.resolve().parent / "cpp", params, mode, shared)
        rust_data = static_metrics([rust_obj], names)
        cpp_data = static_metrics(cpp_objects, names)
        pmu = dict(core=quiet_core(), iterations=list(NATIVE_ITERATIONS), rust={}, cpp={})
        for name in shared:
            rust_data[name]["gem5_cycles_per_op"] = {p: rows[name]["cycles"] for p, rows in rust_table.items()}
            cpp_data[name]["gem5_cycles_per_op"] = {p: rows[name]["cycles"] for p, rows in cpp_table.items()}
            r_cpo, c_cpo = interleaved_native_cycles(rust_guest, cpp_guest, name, pmu["core"], pmu["rust"], pmu["cpp"])
            rust_data[name]["pmu_cycles_per_op"] = r_cpo
            cpp_data[name]["pmu_cycles_per_op"] = c_cpo
        report = compare(params, rust_data, cpp_data, list(rust_table))
        report["pmu_cycles"] = pmu
        ledger.write_text(args.json_out, json.dumps(report, indent=2, allow_nan=False) + "\n")
        ledger.write_text(args.out, render(report))
        return int(bool(report["metrics"]["failed_pairs"] or report["metrics"]["missing"]))


if __name__ == "__main__":
    sys.exit(main())
