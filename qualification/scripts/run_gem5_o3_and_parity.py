"""Measure the Rust gem5 O3 baseline and the pinned C++26 cross-language parity intersection."""
import concurrent.futures
import json
import re
import subprocess
import sys
from pathlib import Path

import ledger
import prepare_host
from run_coherence_c2c_tma import cores, fit

SUITE = "gem5_o3_and_parity"
RUST_PROBES = (
    "bitword_low_matches",
    "bitword_high_matches",
    "flow_select_register_u64",
    "flow_select_u64",
    "flow_select_register_cmp_u64",
    "fast_divisor_u64_div",
    "fast_divisor_u64_div_branchless",
    "fast_divisor_u64_rem",
    "fast_divisor_u64_pow2_rem",
    "fast_divisor_u32_rem",
    "uarch_arch_scalar_gather",
)
# Matches Probe::branchless in xtask/src/hardware.rs.
BRANCHLESS = frozenset((
    "bitword_low_matches",
    "bitword_high_matches",
    "flow_select_register_u64",
    "flow_select_u64",
    "flow_select_register_cmp_u64",
    "fast_divisor_u64_div_branchless",
))
COUNTERS = (
    "numCycles",
    "idleCycles",
    "commitStats0.numOps",
    "rename.renamedInsts",
    "rename.status::Idle",
    "rename.status::Squashing",
    "commit.branchMispredicts",
    "iew.memOrderViolationEvents",
)


def output(*cmd, **kwargs):
    env = kwargs.pop("env", None)
    if env is None:
        env = ledger.clean_env({"LC_ALL": "C", "GLIBC_TUNABLES": "glibc.pthread.rseq=0"})
    if "input" not in kwargs and "stdin" not in kwargs:
        kwargs["stdin"] = subprocess.DEVNULL
    return subprocess.check_output([str(part) for part in cmd], text=True, timeout=240, env=env, **kwargs)


def stats(text):
    data = {}
    for line in text.splitlines():
        words = line.split()
        if len(words) < 2:
            continue
        name = words[0].removeprefix("system.cpu.")
        if name in COUNTERS:
            if name in data or not words[1].isdigit():
                raise ValueError(line)
            data[name] = int(words[1])
    if data.keys() != set(COUNTERS):
        raise ValueError(f"missing counters {set(COUNTERS) - data.keys()}")
    return data


def checksum(text, probe, n):
    values = re.findall(r"UARCH_GEM5 probe=(\w+) n=(\d+) checksum=(\d+)", text)
    if len(values) != 1 or values[0][0] != probe or int(values[0][1]) != n:
        raise ValueError(f"invalid guest output for {probe}, {n}")
    return int(values[0][2])


def gate(points, width, probe):
    if len(points) != 3 or any(p["checksum"] != p["native"] for p in points):
        raise ValueError("guest checksum mismatch")
    x = [p["n"] for p in points]
    slope, r2, drift = fit(x, [p["numCycles"] for p in points])
    slots = []
    branch, violations = 0.0, 0
    for a, b in zip(points, points[1:]):
        cycles, idle, committed, renamed, front, squash, misses, orders = [b[k] - a[k] for k in COUNTERS]
        # Startup/teardown idle time and up to two setup memory-order events do not scale with work.
        idle = max(0, idle)
        if -2 <= orders <= 0:
            orders = 0
        if cycles <= idle or min(renamed, front, squash, misses) < 0 or committed <= 0 or orders != 0:
            raise ValueError(f"invalid differential counters {a} {b}")
        capacity = width * (cycles - idle)
        used = dict(
            retiring=committed,
            bad_speculation=max(0, renamed - committed) + width * squash,
            frontend=width * front,
        )
        used["backend"] = max(0, capacity - sum(used.values()))
        slots.append({k: 100 * v / capacity for k, v in used.items()})
        branch = max(branch, misses / (b["n"] - a["n"]))
        violations += orders
    total = max(s["retiring"] + s["bad_speculation"] + s["frontend"] for s in slots)
    if r2 < 0.999 or drift > 0.05 or total > 105 or (probe in BRANCHLESS and branch > 0.005):
        raise ValueError(f"O3 bounds: {r2=} {drift=} {total=} {branch=}")
    return dict(
        cycles=slope,
        r_squared=r2,
        slope_drift=drift,
        rename_slot_sum_percent=total,
        slot_percent=slots,
        branch_mispredicts_per_op=branch,
        mem_order_violations=violations,
    )


def _select_probe_artifacts(messages, manifest):
    manifest = Path(manifest).resolve()
    rlibs = []
    objs = []
    for line in messages.splitlines():
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg.get("reason") != "compiler-artifact":
            continue
        if msg.get("target", {}).get("name") != "uarch_probes":
            continue
        if Path(msg["manifest_path"]).resolve() != manifest:
            continue
        for filename in msg.get("filenames", ()):
            path = Path(filename)
            if path.suffix == ".rlib":
                rlibs.append(path)
            elif path.suffix == ".o":
                objs.append(path)
    if len(rlibs) != 1:
        raise ValueError(f"expected one uarch_probes .rlib, found {rlibs}")
    rlib = rlibs[0]
    if not objs:
        stem = rlib.stem.removeprefix("lib")
        candidate = rlib.with_name(f"{stem}.o")
        if candidate.is_file():
            objs.append(candidate)
    if len(objs) != 1 or not objs[0].is_file():
        raise ValueError(f"expected one uarch_probes .o sidecar, found {objs}")
    return rlib, objs[0]


def build_rust_guest(root, build_dir):
    """Build freestanding static Rust gem5 guest and return (guest_path, rlib_path, obj_path)."""
    root = Path(root).resolve()
    build_dir = Path(build_dir).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)
    env = ledger.build_env(
        build_dir,
        {
            "CARGO_PROFILE_RELEASE_LTO": "off",
            "CARGO_ENCODED_RUSTFLAGS": "-Ctarget-cpu=x86-64",
            "CARGO_BUILD_JOBS": ledger.BUILD_JOBS,
        },
    )
    target = "x86_64-unknown-linux-gnu"
    messages = output(
        "cargo", "rustc", "--locked", "-p", "uarch-probes", "--release", "--lib",
        "--message-format=json", "--target", target, "--target-dir", str(build_dir),
        "--", "--emit=llvm-ir,asm,obj,link",
        env=env, cwd=root,
    )
    rlib, obj = _select_probe_artifacts(messages, root / "crates/uarch-probes/Cargo.toml")
    codegen = (root / "xtask/src/codegen.rs").read_text(encoding="utf-8")
    code = codegen.split('const GEM5_GUEST: &str = r#"', 1)[1].split('"#;', 1)[0]
    guest = build_dir / "uarch_gem5_guest"
    cmd = [
        "rustc", "--edition=2024", "-Dwarnings", "-O",
        "-Ctarget-cpu=x86-64", "-Cpanic=abort", "-Crelocation-model=static",
        "-Clink-arg=-nostdlib", "-Clink-arg=-static", "-Clink-arg=-Wl,--no-dynamic-linker",
        "--extern", f"uarch_probes={rlib}",
        "-o", str(guest), "-",
    ]
    rmeta = rlib.with_suffix(".rmeta")
    if rmeta.is_file():
        cmd.extend(["--extern", f"uarch_probes={rmeta}"])
    dep_dirs = sorted({p.parent for p in build_dir.rglob("*") if p.suffix in (".rlib", ".so", ".rmeta", ".dylib")})
    for directory in dep_dirs:
        cmd.extend(["-L", f"dependency={directory}"])
    output(*cmd, input=code, cwd=root, env=env)
    headers = output("readelf", "-lW", str(guest), env=env)
    if "INTERP" in headers or "DYNAMIC" in headers:
        raise ValueError("gem5 guest must be a static ELF without PT_INTERP or DYNAMIC")
    return guest, rlib, obj


def rust_reference_checksum(probe, n):
    """Independent scalar oracle matching xtask/src/hardware.rs for Rust GEM5_GUEST probes."""
    mask64 = (1 << 64) - 1
    acc = 0
    for i in range(n):
        inp = (i & 255) | (((i >> 3) & 7) << 8) | (((i >> 4) & 15) << 60)
        if probe == "bitword_low_matches":
            val = int((inp & 0x703) == 0x301)
        elif probe == "bitword_high_matches":
            val = int((inp & 0xF000_0000_0000_0001) == 0x3000_0000_0000_0001)
        elif probe in ("flow_select_register_u64", "flow_select_u64"):
            val = inp if (inp & 1) == 0 else (inp ^ mask64)
        elif probe == "flow_select_register_cmp_u64":
            inv = inp ^ mask64
            val = inp if inp < inv else inv
        elif probe in ("fast_divisor_u64_div", "fast_divisor_u64_div_branchless"):
            val = inp // 97
        elif probe == "fast_divisor_u64_rem":
            val = inp % 97
        elif probe == "fast_divisor_u64_pow2_rem":
            val = inp & 63
        elif probe == "fast_divisor_u32_rem":
            val = (inp & 0xFFFF_FFFF) % 97
        elif probe == "uarch_arch_scalar_gather":
            val = sum(((inp >> (b * 2)) & 1) << b for b in range(32))
        else:
            raise ValueError(f"unknown Rust probe {probe}")
        acc = ((acc * 0x9E37_79B9_7F4A_7C15) + (val ^ (((i + 1) * 0xBF58_476D_1CE4_E5B9) & mask64))) & mask64
    return acc


def simulate(root, guest, dest, params, mode, probes):
    root = Path(root).resolve()
    dest = Path(dest)
    simulator = prepare_host.find_tool("gem5.opt", r"^gem5 version \d")[0]
    config = root / "scripts/gem5/o3_sim.py"
    cpus = cores()[:4]
    profiles = params["profiles"][mode]
    jobs = [(profile, name, n) for profile in profiles for name in probes for n in params["iterations"]]
    is_rust = root == ledger.REPOSITORY.resolve()
    widths = {}
    for profile in profiles:
        dump_args = ["--profile", profile, "--dump-profile-json"] if is_rust else ["--dump-profile-json", profile]
        widths[profile] = json.loads(output(sys.executable, config, *dump_args))["slot_width"]

    sim_env = ledger.clean_env({"LC_ALL": "C", "GLIBC_TUNABLES": "glibc.pthread.rseq=0"})

    def worker(index):
        for profile, name, n in jobs[index::len(cpus)]:
            directory = dest / profile / name / n
            directory.mkdir(parents=True, exist_ok=True)
            args = ["--probe", name, "--iterations", n]
            native = checksum(output(guest, *args, env=sim_env), name, int(n))
            if is_rust and native != rust_reference_checksum(name, int(n)):
                raise ValueError(f"native Rust guest oracle mismatch for {name} n={n}")
            with (directory / "console.log").open("w", encoding="utf-8") as log:
                subprocess.run(
                    [
                        "taskset", "-c", str(cpus[index]), str(simulator),
                        "--outdir", str(directory), str(config),
                        "--profile", profile, "--binary", str(guest), *args,
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=sim_env,
                    timeout=180,
                    check=True,
                )
            measured = checksum((directory / "console.log").read_text(encoding="utf-8"), name, int(n))
            point = dict(n=int(n), native=native, checksum=measured, **stats((directory / "stats.txt").read_text()))
            (directory / "point.json").write_text(json.dumps(point), encoding="utf-8")

    with concurrent.futures.ThreadPoolExecutor(len(cpus)) as pool:
        list(pool.map(worker, range(len(cpus))))

    table = {}
    for profile in profiles:
        table[profile] = {}
        for name in probes:
            points = [json.loads((dest / profile / name / n / "point.json").read_text()) for n in params["iterations"]]
            try:
                result = gate(points, widths[profile], name)
            except ValueError as error:
                raise ValueError(f"{profile}/{name}: {error}") from error
            table[profile][name] = dict(points=points, width=widths[profile], **result)
    ledger.write_text(dest / "measurements.json", json.dumps(table, indent=2))
    return table


def rust_o3(ctx):
    rust_dir = ctx.out_dir / "rust"
    (rust_dir / "measurements.json").unlink(missing_ok=True)
    guest, rlib, obj = build_rust_guest(ledger.REPOSITORY, ledger.ROOT / "target/gem5-guest")
    ledger.write_text(
        rust_dir / "artifacts.json",
        json.dumps({"guest": str(guest), "rlib": str(rlib), "obj": str(obj)}, indent=2) + "\n",
    )
    probes = ctx.parameters["rust_gem5_probes"]
    table = simulate(ledger.REPOSITORY, guest, rust_dir, ctx.parameters, ctx.mode, probes)
    entries = [row for profile in table.values() for row in profile.values()]
    return dict(
        profiles=len(table),
        probes=min(map(len, table.values())),
        points=min(len(r["points"]) for r in entries),
        r_squared=min(r["r_squared"] for r in entries),
        checksum_mismatches=sum(p["native"] != p["checksum"] for r in entries for p in r["points"]),
        failed_probes=0,
        branch_mispredicts_per_op=max(
            rows[n]["branch_mispredicts_per_op"] for rows in table.values() for n in BRANCHLESS if n in rows
        ),
        **{
            key: max(r[key] for r in entries)
            for key in ("slope_drift", "rename_slot_sum_percent", "mem_order_violations")
        },
    )


def negative(ctx):
    table = json.loads((ctx.out_dir / "rust/measurements.json").read_text(encoding="utf-8"))
    row = next(iter(table.values()))["flow_select_register_cmp_u64"]
    probe = "flow_select_register_cmp_u64"
    gate(row["points"], row["width"], probe)

    mutants_rejected = 0
    bad_checksum = [dict(p) for p in row["points"]]
    bad_checksum[1]["checksum"] ^= 1
    try:
        gate(bad_checksum, row["width"], probe)
    except ValueError as error:
        if str(error) != "guest checksum mismatch":
            raise
        mutants_rejected += 1
    else:
        raise ValueError("corrupted checksum accepted")

    bad_branch = [dict(p) for p in row["points"]]
    bad_branch[-1]["commit.branchMispredicts"] += 1000
    try:
        gate(bad_branch, row["width"], probe)
    except ValueError as error:
        if not str(error).startswith("O3 bounds:"):
            raise
        mutants_rejected += 1
    else:
        raise ValueError("branch mispredict regression accepted")

    return dict(
        baseline_accepted=1,
        mutants_rejected=mutants_rejected,
        violation="gem5_oracle_or_branch_gate_caught",
    )


def parity(ctx):
    reference, _ = prepare_host.find_reference()
    target = ctx.out_dir / "parity.json"
    subprocess.run(
        [
            sys.executable, "-B", str(Path(__file__).with_name("compare_cross_lang.py")),
            "--rust", str(ctx.out_dir / "rust"),
            "--cpp", str(reference),
            "--out", str(ctx.out_dir / "parity.md"),
            "--json-out", str(target),
        ],
        stdin=subprocess.DEVNULL,
        env=ledger.clean_env({"LC_ALL": "C"}),
        check=True,
    )
    return json.loads(target.read_text(encoding="utf-8"))["metrics"]


if __name__ == "__main__":
    sys.exit(
        ledger.suite_main(
            SUITE,
            {
                f"{SUITE}.o3_3pt_differential": rust_o3,
                f"{SUITE}.cross_lang_uarch_cpp": parity,
                f"{SUITE}.neg_gem5_checksum_or_branch_regression": negative,
            },
        )
    )
