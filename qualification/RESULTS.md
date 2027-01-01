# Qualification results

Both strict runs completed with exit code 0. Each caught all seven negative
controls. These measurements describe one quiet host. See the
[reproduction guide](README.md) for commands and prerequisites.

## Inputs and provenance

- Base `uarch-rs` revision `68cf8b431c2cca2a3be2ae2092fdd25344978644` and
  pinned C++26 `uarch` reference `4635f7303dea800d345fac522313193b0a2da04e`.
- Host platform: AMD RYZEN AI MAX+ 395 w/ Radeon 8060S (16 physical cores, 32
  threads), Linux `7.3.8-070308-generic`.
- Both run directories below are relative to `qualification/`. Each contains
  `host.json`, `results.jsonl`, and per-suite artifacts. Raw output trees are
  local and excluded from Git.

| Ledger | SHA-256 |
| --- | --- |
| `out/final-quick/results.jsonl` | `786e093deec10cdc20916f14b8dfe5168cda369159b983ba8224a28ed490a1e5` |
| `out/final-full/results.jsonl` | `08a5097f69337a7090088f14b7441a47d62fd9bc6b80f8db9d1402897dc97183` |

| Tool | Version from `host.json` |
| --- | --- |
| `AMDuProfCLI` | `AMDuProfCLI Version 5.3.521.0` |
| `AMDuProfPcm` | `AMDuProfPcm Version 5.3.521.0 (PUBLIC)` |
| `cargo` | `cargo 1.103.0-nightly (09f5d233d 2026-12-22)` |
| `cargo-fuzz` | `cargo-fuzz 0.13.2` |
| `cargo-miri` | `miri 0.1.0 (33686a5743 2026-12-24)` |
| `clang-glibc` | `clang version 21.0.0 (bloomberg/clang-p2996 060be176)` |
| `cmake` | `cmake version 4.4.5` |
| `gem5.opt` | `gem5 version 26.0.0.0` |
| `llvm-mca` | `Ubuntu LLVM version 23.0.0` |
| `llvm-nm` | `LLVM version 23.1.8-rust-1.103.0-nightly` |
| `llvm-objdump` | `LLVM version 23.1.8-rust-1.103.0-nightly` |
| `llvm-readobj` | `LLVM version 23.1.8-rust-1.103.0-nightly` |
| `llvm-size` | `LLVM version 23.1.8-rust-1.103.0-nightly` |
| `ninja` | `1.13.2` |
| `perf` / `perf c2c` | `perf version 6.8.12` |
| `rustc-msrv` | `rustc 1.95.0 (59807616e 2026-04-14)` |
| `rustc-nightly` | `rustc 1.103.0-nightly (33686a574 2026-12-24)` |
| `taskset` | `taskset from util-linux 2.39.3` |
| `uarch-cpp` | `4635f7303dea800d345fac522313193b0a2da04e` |

| Frozen input | SHA-256 |
| --- | --- |
| `codegen_contract_matrix.json` | `46983c78b5c919686637c39e783724c7b4971e968f6c12ea1db5fa86fc969853` |
| `formal_domain_matrix.json` | `f6098ecdcf59085044dc4e6ba99642aa02c0ce11dd3354ad802889eef770e04b` |
| `hardware_parity_matrix.json` | `b020f81e2346ff3880f0d45042a37ec71fa6efb579463fb743d4627f626dcb0e` |
| `result_schema.json` | `151adbbe6da90d2afa01c23405cb76f0766231c4247dfdd75a25b12ef0a8c4a7` |

## Suite outcomes

Counts are PASS / NEG_CAUGHT / FAIL.

| Suite | Quick | Full |
| --- | --- | --- |
| `abi_codegen_matrix` | 4 / 2 / 0 | 4 / 2 / 0 |
| `compile_contract` | 4 / 1 / 0 | 4 / 1 / 0 |
| `formal_fuzz_san` | 9 / 1 / 0 | 9 / 1 / 0 |
| `domain_isa_matrix` | 4 / 1 / 0 | 4 / 1 / 0 |
| `coherence_c2c_tma` | 3 / 1 / 0 | 3 / 1 / 0 |
| `gem5_o3_and_parity` | 2 / 1 / 0 | 2 / 1 / 0 |
| Total | 26 / 7 / 0 | 26 / 7 / 0 |

| Control (both modes) | Mutants caught | Observed violation |
| --- | --- | --- |
| `neg_injected_div_or_spill` | 2 | `codegen_forbidden_opcode_or_spill_caught` |
| `neg_wrong_branch_weight` | 2 | `ir_branch_weight_direction_caught` |
| `neg_forged_token_or_padding_escape` | 2 | `compile_contract_rejection_caught` |
| `neg_oracle_or_miri_ub_injected` | 2 | `oracle_or_miri_ub_defect_caught` |
| `neg_unverified_domain_mint` | 5 | `unverified_domain_rejected` |
| `neg_branchy_select_and_64b_sharing` | 2 | `branch_miss_and_hitm_regression_caught` |
| `neg_gem5_checksum_or_branch_regression` | 2 | `gem5_oracle_or_branch_gate_caught` |

## ABI, codegen, and compile contracts

- `nightly_5cpu_asm_ir_mca`: audited all 36 `GATES` symbols across `x86-64`,
  `x86-64-v3`, `znver2`, `znver4`, and `x86-64-v4` (ASM, LLVM IR, `!prof`
  weights, symbols, sections, text sizes 1012 to 1018 bytes) with 0 violations.
  MCA reciprocal throughput: `flow_select_register_cmp_u64` 0.7 / 0.7 / 1.0
  and `fast_divisor_u64_div_branchless` 3.5 / 3.5 / 5.5 (`znver4` / `znver5` /
  `sapphirerapids`).
- `msrv_codegen_parity`: `rustc 1.95.0` passed all 36 gates (997 text bytes,
  `flow_likely` `[2000, 1]`, `flow_unlikely` `[1, 2000]`) with 0 mismatches vs
  nightly.
- `aarch64_abi_ir`: all 6 AAPCS64 shapes lowered to register signatures plus
  align-16 Rust ABI control, 0 mismatches.
- `cpp_ffi_layout_parity`: `CacheAlignedU64` (64/64), `IsolatedU64` (128/128),
  `FastDivisorU64` (24/8 plus 10 divisor word triples), and `BitWordU64`
  (8/8, raw `4295011073`) matched C++26 P2996 with 0 mismatches.
- `const_fn_runtime_parity`: 10 families, 567 assertions, 0 mismatches.
- `trybuild_ui_matrix`: 94 fixtures (9 pass, 83 fail, 2 support), 0 unexpected
  results. After the recorded `2026-12-24` nightly runs,
  `pattern_removed_word_aliases.stderr` was refreshed for `rustc
  1.103.0-nightly (6537fe452 2026-12-31)` `E0599` macro-struct note rendering
  and re-verified across all 94 fixtures (8/8 e2e suites passing).
- `bare_metal_nostd_purity`: `x86_64-unknown-none` (`-Z build-std=core`), 3
  crates (`uarch-tiers`, `uarch-core`, `uarch-arch`), 8 exported `nostd_*`
  symbols, 0 `std`, 0 `alloc`, 0 hot panic symbols.
- `external_consumer_hygiene`: 9 macros, 7 shadowed items, 0 failures on both
  `nightly` and `1.95.0`.

## Oracles, fuzzing, Miri, and sanitizers

The cross-tier differential oracle checked 1,000,000 random inputs in quick
mode and 10,000,000 in full mode across all 4 x86 tiers (`Scalar`, `X86V3`,
`X86V3SlowPdep`, `X86V4`) with 0 mismatches.

Time floors were 8 and 60 seconds per fuzz target under a 1024 MiB RSS cap.
Each cell shows runs / actual seconds / peak RSS (MiB). All targets reported
0 crashes.

| Target | Quick | Full |
| --- | --- | --- |
| `fuzz_host_parsers` | 834396 / 11 / 520 | 3846375 / 66 / 511 |
| `fuzz_cpuid_policy` | 49835 / 11 / 117 | 293581 / 66 / 418 |
| `fuzz_fast_divisor` | 5380410 / 11 / 522 | 34926578 / 66 / 540 |
| `fuzz_bit_algebra` | 6416773 / 11 / 537 | 38370833 / 66 / 541 |
| `fuzz_pool_text` | 1609647 / 11 / 280 | 10700572 / 66 / 484 |

| Check | Quick | Full |
| --- | --- | --- |
| `miri_sb_tb_matrix` (2 models, 3 crates) | 158 passed / 0 UB | 158 passed / 0 UB |
| `san_nightly_asan` | 82 checks / 0 reports | 82 checks / 0 reports |
| `san_nightly_tsan` (8 threads, 4 entries) | 0 data races | 0 data races |

## Domain FSM, quirks, and AArch64 hwcap

- `cpuinfo_and_domain_fsm`: 4 `DomainEvidence` kinds, 5 Linux flag aliases,
  28 malformed records rejected, 6 affinity/heterogeneous rejections, 0
  failures.
- `wide_quirks_truth_table`: 8 Intel downclocking models across 150 policy and
  environment combinations, 0 mismatches.
- `live_host_affinity`: `taskset -c 0` (`DirectSingleton`) and `taskset -c 0,1`
  (`ProcCpuinfoCrossChecked`), 0 unverified domains.
- `aarch64_hwcap_policy`: compiled `uarch-detect` AArch64 LLVM IR executed
  across all 8 `(neon, sve, sve2)` states (`ir_checks = 3`, `combinations = 8`,
  0 mismatches).

## Cache-line sharing

HITM combines local and remote loads. The throughput ratio divides each layout
by the packed 8-byte layout in the same run.

| Mode | Layout | HITM | Ops per second | Ratio |
| --- | --- | --- | --- | --- |
| Quick | `isolated_128` | 0 | 473690193.63 | 3.0525 |
| Quick | `cache_aligned_64` | 0 | 469055682.59 | 3.0227 |
| Quick | `packed_8` | 115 | 155179694.12 | 1.0000 |
| Full | `isolated_128` | 0 | 461656814.91 | 2.8855 |
| Full | `cache_aligned_64` | 1 | 469102548.75 | 2.9321 |
| Full | `packed_8` | 379 | 159990718.56 | 1.0000 |

## Zen 5 pipeline slots

Three-point fits use synchronized counter deltas on core 15. `c2c_tma_driver`
is linked with `-Z plt=yes` so `mold` relaxes `#[no_mangle]` probe calls to
direct PC-relative `callq` instructions, avoiding indirect-call BTB jitter.
Full-run median and maximum `slope_drift` across 9 trials: select 0.000395 and
0.002028; division 0.000758 and 0.011431. Both probes recorded 0 heap
allocations and `min_active_ratio = 1.0`.

| Quick metric | `flow_select_register_cmp_u64` | `fast_divisor_u64_div_branchless` |
| --- | --- | --- |
| Cycles per operation | 5.00067990625 | 9.136527875 |
| `r_squared` | 0.99999999789 | 0.99999988277 |
| `slope_drift` | 0.00015906267 | 0.00118677668 |
| `tma_sum_percent` | 99.99870975 | 99.99875960 |
| Retiring (%) | 49.98961243 | 54.72273921 |
| Bad speculation (%) | 0.0 | 0.00633654 |
| Frontend (%) | 50.00859815 | 0.01707552 |
| Backend (%) | 0.00042189 | 45.25185171 |
| SMT (%) | 0.00012368 | 0.00075662 |
| Branch misses per op | 0.00000575 | 0.00000875 |

| Full metric | `flow_select_register_cmp_u64` | `fast_divisor_u64_div_branchless` |
| --- | --- | --- |
| Cycles per operation | 5.0008563125 | 9.13478165625 |
| `r_squared` | 0.99999998703 | 0.99999995219 |
| `slope_drift` | 0.00039459511 | 0.00075771475 |
| `tma_sum_percent` | 99.99873795 | 99.99867240 |
| Retiring (%) | 49.98239073 | 54.28541077 |
| Bad speculation (%) | 0.0 | 0.06030495 |
| Frontend (%) | 50.01341170 | 0.01965187 |
| Backend (%) | 0.00175145 | 45.62703105 |
| SMT (%) | 0.00212712 | 0.00627375 |
| Branch misses per op | 0.00000625 | 0.00000875 |

## ABBA block timings

Each ratio divides the branchless candidate by its baseline (`native_div` or
`branchy_select_mutant`) within the same interleaved trial, then takes the
median across trials. All ratios stay below 1.0 with 0 heap allocations.

| Mode | Kernel | Median | P99 | P99.9 |
| --- | --- | --- | --- | --- |
| Quick | `divisor` | 0.770389 | 0.723733 | 0.792105 |
| Quick | `select` | 0.205778 | 0.200227 | 0.276066 |
| Full | `divisor` | 0.775259 | 0.711328 | 0.840732 |
| Full | `select` | 0.205378 | 0.206808 | 0.293464 |

## Three-point gem5 O3 measurements

Each profile ran the freestanding static Rust guest at 512, 2560, and 4608
iterations across all 11 probes (including `flow_select_register_cmp_u64`,
`fast_divisor_u64_div_branchless`, and `fast_divisor_u64_pow2_rem`).

| Metric | Quick | Full |
| --- | --- | --- |
| profiles | 2 | 3 |
| probes | 11 | 11 |
| points | 3 | 3 |
| `r_squared` | 1.0 | 1.0 |
| `slope_drift` | 0.0 | 0.0 |
| `branch_mispredicts_per_op` | 0.0 | 0.0 |
| `rename_slot_sum_percent` | 90.17857143 | 90.17857143 |
| `mem_order_violations` | 0 | 0 |
| `checksum_mismatches` | 0 | 0 |

| Probe | `o3-w6-rob320` | `o3-w8-rob448` | `o3-w6-rob512` |
| --- | --- | --- | --- |
| `bitword_low_matches` | 15.0 | 13.0 | 15.0 |
| `bitword_high_matches` | 16.0 | 13.0 | 16.0 |
| `flow_select_register_u64` | 18.0 | 14.0 | 18.0 |
| `flow_select_u64` | 18.0 | 14.0 | 18.0 |
| `flow_select_register_cmp_u64` | 18.0 | 14.0 | 18.0 |
| `fast_divisor_u64_div` | 19.0 | 17.0 | 19.0 |
| `fast_divisor_u64_div_branchless` | 21.0 | 19.0 | 21.0 |
| `fast_divisor_u64_rem` | 21.0 | 19.0 | 21.0 |
| `fast_divisor_u64_pow2_rem` | 17.0 | 14.0 | 17.0 |
| `fast_divisor_u32_rem` | 19.0 | 15.0 | 19.0 |
| `uarch_arch_scalar_gather` | 185.0 | 151.0 | 185.0 |

## Rust 2024 and C++26 comparison

Both runs recorded 13 static pairs and 9 shared runtime pairs with 0 missing
values and 0 failed pairs against pinned C++26 `uarch`
(`4635f7303dea800d345fac522313193b0a2da04e`). Each cell lists Rust first and
C++26 second from `out/final-full/gem5_o3_and_parity/parity.json`. Both guests
retain their own input streams and loop wrappers.

### Static instruction counts and LLVM-MCA reciprocal throughput

| Probe | Instructions | `znver4` | `znver5` |
| --- | --- | --- | --- |
| `bitword_low_matches` | 4 / 4 | 1.0 / 1.0 | 1.0 / 1.0 |
| `bitword_high_matches` | 6 / 4 | 2.5 / 1.0 | 2.5 / 1.0 |
| `flow_select_register_u64` | 4 / 4 | 0.7 / 0.7 | 0.7 / 0.7 |
| `flow_select_u64` | 4 / 4 | 0.7 / 0.7 | 0.7 / 0.7 |
| `flow_select_register_cmp_u64` | 4 / 4 | 0.7 / 0.7 | 0.7 / 0.7 |
| `fast_divisor_u64_div` | 16 / 20 | 3.0 / 3.5 | 3.0 / 3.5 |
| `fast_divisor_u64_div_branchless` | 19 / 19 | 3.5 / 3.5 | 3.5 / 3.5 |
| `fast_divisor_u64_rem` | 22 / 23 | 4.0 / 4.0 | 4.0 / 4.0 |
| `fast_divisor_u64_pow2_rem` | 7 / 4 | 1.2 / 0.7 | 1.2 / 0.7 |
| `fast_divisor_u32_rem` | 5 / 6 | 4.0 / 4.0 | 4.0 / 4.0 |
| `x86_v3_gather` | 2 / 2 | 1.0 / 1.0 | 1.0 / 1.0 |
| `x86_v3_slow_pdep_gather` | 18 / 17 | 3.0 / 2.8 | 3.0 / 2.8 |
| `uarch_arch_scalar_gather` | 19 / 19 | 3.2 / 3.2 | 3.2 / 3.2 |

### Shared runtime cycles per operation

| Probe | Native PMU | `o3-w6-rob320` | `o3-w8-rob448` | `o3-w6-rob512` |
| --- | --- | --- | --- | --- |
| `bitword_low_matches` | 5.922 / 6.505 | 15.0 / 16.000 | 13.0 / 16.0 | 15.0 / 16.000 |
| `bitword_high_matches` | 6.210 / 7.120 | 16.0 / 17.0 | 13.0 / 16.0 | 16.0 / 17.0 |
| `flow_select_register_u64` | 7.398 / 5.378 | 18.0 / 13.0 | 14.0 / 13.0 | 18.0 / 13.0 |
| `flow_select_u64` | 7.408 / 5.383 | 18.0 / 13.0 | 14.0 / 13.0 | 18.0 / 13.0 |
| `flow_select_register_cmp_u64` | 6.388 / 5.001 | 18.0 / 13.0 | 14.0 / 13.0 | 18.0 / 13.0 |
| `fast_divisor_u64_div` | 7.733 / 7.045 | 19.0 / 20.0 | 17.0 / 20.0 | 19.0 / 20.0 |
| `fast_divisor_u64_div_branchless` | 9.078 / 7.500 | 21.0 / 26.000 | 19.0 / 26.0 | 21.0 / 26.000 |
| `fast_divisor_u32_rem` | 6.750 / 5.430 | 19.0 / 25.000 | 15.0 / 25.0 | 19.0 / 25.0 |
| `uarch_arch_scalar_gather` | 68.136 / 66.892 | 185.0 / 182.0 | 151.0 / 150.0 | 185.0 / 182.0 |

### Runtime coverage limits

Both PMU and gem5 cells for these 4 probes remain explicitly marked
`unsupported_in_pinned_reference` while static metrics appear above.

| Probe | Reason |
| --- | --- |
| `fast_divisor_u64_rem` | Present in Rust guest; absent from C++ `uarch_gem5_probe` |
| `fast_divisor_u64_pow2_rem` | Present in Rust guest; absent from C++ `uarch_gem5_probe` |
| `x86_v3_gather` | Requires x86-64-v3 BMI2 outside baseline gem5 guest |
| `x86_v3_slow_pdep_gather` | Requires x86-64-v3 VEX outside baseline gem5 guest |
