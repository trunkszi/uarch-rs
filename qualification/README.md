# Reproducing the qualification runs

Run these commands from the repository root. The [measurement ledger](RESULTS.md)
describes one host and two runs. Use a fresh output directory for each attempt
to keep raw evidence separate.

## Prepare a quiet Linux host

- Use a physical x86-64 Zen 4 or Zen 5 machine with working PMU access, at
  least two available physical cores, and idle SMT siblings. Keep unrelated
  builds and benchmarks off the host. Check that `perf` can record
  cache-to-cache events and that AMD uProf can access its counters.
- Install Python 3, `pytest`, Cargo, `rustc` nightly (with `rust-src`, `miri`,
  and `llvm-tools`), `rustc` 1.95.0 (MSRV), `cargo-fuzz`, and the
  `aarch64-unknown-linux-gnu` Rust target.
- Provide LLVM 23 tools (`llvm-mca`, `llvm-nm`, `llvm-objdump`,
  `llvm-readobj`, and `llvm-size`), CMake 3 or newer, Ninja, and Clang 21
  with P2996 reflection (`TOOLCHAIN_ROOT/clang-glibc/bin/clang++`) for C++26
  FFI layout and runtime comparison.
- Provide `taskset`, kernel-compatible `perf` with `c2c`, `AMDuProfCLI`,
  `AMDuProfPcm`, and an x86 `gem5.opt` with O3 support.
- Set `UARCH_CPP_DIR` to a clean `uarch` C++26 checkout at
  `4635f7303dea800d345fac522313193b0a2da04e`. The runner builds C++ reference
  targets out-of-tree under `qualification/target/cpp-reference/` and never
  writes inside the reference checkout.
- Allow the runner to open `/run/lock/uarch-rs-qual.lock`. Keep the same user
  and environment throughout the run.

Check the tool inventory, frozen specifications, and offline tests before
measuring. The offline tests verify the runners and failure paths without
collecting hardware counters.

```sh
unset LD_PRELOAD QUAL_LOCK_HELD
export CARGO_BUILD_JOBS=3
python3 qualification/scripts/prepare_host.py --check --json
(cd qualification/spec && sha256sum -c SHA256SUMS)
pytest -q qualification/scripts/test_foundation.py \
  qualification/scripts/test_codegen_contract.py \
  qualification/scripts/test_formal_domain.py \
  qualification/scripts/test_hardware_parity.py
```

## Run all six suites

Quick mode uses shorter fuzz budgets and two simulation profiles. Run it first.

```sh
python3 qualification/scripts/run.py --suite all --mode quick \
  --strict-tools --out-dir qualification/out/final-quick
```

Run full mode after the quick command exits with status 0.

```sh
python3 qualification/scripts/run.py --suite all --mode full \
  --strict-tools --out-dir qualification/out/final-full
```

The runner holds an exclusive host lock and executes suites in order. Child
processes inherit the lock protocol. Leave `QUAL_LOCK_HELD` unset when starting
a run. Builds cap parallelism at three jobs and keep temporary directories
under `qualification/target/`. Each suite has a two-hour quick or eight-hour
full deadline including cold builds. Each of the five fuzz targets enforces a
1024 MiB RSS limit and an 8-second quick or 60-second full time floor.

## Repeat a single suite

Replace the suite name and use a distinct output directory for each run.

```sh
python3 qualification/scripts/run.py --suite coherence_c2c_tma \
  --mode full --strict-tools --out-dir qualification/out/repeat
```

| Suite | Evidence |
| --- | --- |
| `abi_codegen_matrix` | 5-CPU ASM/IR/MCA, MSRV parity, AArch64 IR, C++26 FFI |
| `compile_contract` | `const fn` parity, trybuild UI, bare-metal `no_std`, hygiene |
| `formal_fuzz_san` | 4-tier oracle, 5 fuzz targets, Miri SB+TB, ASan, TSan |
| `domain_isa_matrix` | Domain FSM, quirks table, live `taskset`, AArch64 `hwcap` |
| `coherence_c2c_tma` | `perf c2c` sharing, Zen 5 3-point TMA, interleaved ABBA |
| `gem5_o3_and_parity` | 11-probe O3 simulation and Rust vs C++26 comparison |

## Inspect the evidence

The output directory contains `host.json`, a cumulative `results.jsonl`
rewritten after each suite, and one subdirectory per suite. Keep raw logs with
the ledger. A partial file after interruption does not establish completion.
Verify the final exit status and all seven negative controls. Each control must
produce `NEG_CAUGHT` with its specified violation.

| Exit | Meaning |
| --- | --- |
| 0 | Every requested suite reconciled against the frozen specs |
| 1 | A case, suite process, or reconciliation check failed |
| 2 | Invalid invocation, altered spec, or missing strict prerequisite |

The final suite writes `rust/measurements.json`, `parity.md`, and
`parity.json`. To repeat just the comparison against the pinned C++26 checkout,
keep the full run's Rust measurements in place and run:

```sh
mkdir -p qualification/out/comparison
python3 qualification/scripts/compare_cross_lang.py \
  --rust qualification/out/final-full/gem5_o3_and_parity/rust \
  --cpp "$UARCH_CPP_DIR" \
  --out qualification/out/comparison/parity.md \
  --json-out qualification/out/comparison/parity.json
```

Only shared runtime probes have paired simulation and PMU data. A field marked
`unsupported_in_pinned_reference` has no corresponding measurement in that
reference or requires BMI2/VEX instructions outside the baseline gem5 guest.
Never substitute zero for it.
