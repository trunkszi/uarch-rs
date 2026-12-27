//! Microarchitecture coding constitution for agents.
//!
//! Downstream `AGENTS.md` files point here. Rules the compiler can see are
//! pinned by doctests in this module, so `cargo test --doc -p uarch` fails
//! when the constitution and the macros drift apart.
//!
//! # Top-down Microarchitecture Analysis
//!
//! Design every hot loop against one primary bottleneck. A transform that
//! helps a different quadrant often makes the real one worse.
//!
//! ## Memory Bound
//!
//! The core is stalled on data that is not in the right cache.
//!
//! - Pack related hot values densely. Separate independently written values
//!   with [`Isolated`](crate::layout::Isolated) (128-byte alignment).
//! - Stream sequential, cache-line-dense records. A dependent pointer chase
//!   burns the memory pipes and the ROB.
//! - Prefetch a line you are about to read. Do not write-prefetch
//!   (`prefetchw` / [`PrefetchWrite`](crate::arch::PrefetchWrite), `prfm pstl1keep`)
//!   a line another core may read or write. The request takes the line
//!   Exclusive, forces an RFO, and is still only a hint.
//! - `#[cache_line]` bodies are exact multiples of 64 bytes. A short struct
//!   is rejected so the next field cannot silently share the line.
//!
//! ```
//! use uarch::cache_line;
//!
//! #[cache_line]
//! struct Line {
//!     raw: [u8; 64],
//! }
//!
//! let size = core::mem::size_of::<Line>();
//! let align = core::mem::align_of::<Line>();
//! assert_eq!(size, 64);
//! assert_eq!(align, 64);
//! ```
//!
//! ```compile_fail
//! use uarch::cache_line;
//!
//! #[cache_line]
//! struct ShortLine {
//!     body: [u8; 56],
//! }
//! ```
//!
//! ## Bad Speculation
//!
//! The frontend fetched the wrong path. See [Predication](#predication).
//!
//! - Data-dependent branches near 50/50 use [`predicate`](crate::flow::predicate) and
//!   `select` or its machine-word counterpart `select_register`. Each evaluates
//!   both arms and uses `core::hint::select_unpredictable`. The compiler can
//!   reuse comparison flags, fold constants, or eliminate an unused result.
//!   Generated instructions such as `cmov` and `csel` depend on the target.
//! - Branches that are taken or not-taken well above 99% stay as `if`.
//!   Put [`cold_path`](crate::cold_path) on the rare arm, or mark the rare
//!   function with `#[cold_sink]` (`#[cold] #[inline(never)]`).
//! - Do not rewrite a predictable branch as `select`. `cmov` waits for both
//!   arms and lengthens the critical path.
//!
//! ## Core Bound
//!
//! The backend ports are full and the instruction stream is already in cache.
//!
//! - Keep independent accumulators. [`reduce_lanes`](crate::flow::reduce_lanes)
//!   starts each lane at the monoid identity and folds `init` once at the end.
//! - Precompute a [`FastDivisorU64`](crate::arithmetic::FastDivisorU64) or
//!   [`FastDivisorU32`](crate::arithmetic::FastDivisorU32) outside the loop.
//!   Use `div`, `rem`, or `div_rem` for a fixed divisor. When table lookups
//!   mix divisor classes, `FastDivisorU64::div_branchless`, `rem_branchless`,
//!   and `div_rem_branchless` avoid branching on the divisor class.
//! - [`PowerOfTwo`](crate::arithmetic::PowerOfTwo) is an `and` with a compile-time mask.
//! - `wrapping_add_top_field` is only for a field whose high bit is 63, so the add cannot
//!   carry into a neighbor. Any other field uses `wrapping_add_field`.
//!
//! ## Front-End Bound
//!
//! Fetch, decode, or the uop cache is the limit.
//!
//! - Mark the hot body `#[hot_inline]` (`#[inline(always)]`) and keep cold
//!   failure paths in `#[cold_sink]` so they land in `.text.unlikely.*`.
//! - `#[multiversion]` specializes free functions and inherent methods.
//!   Inherent methods require `self`, `mut self`, `&self`, or `&mut self`.
//!   Trait impl methods and receiverless associated functions are unsupported.
//!   Declare `A: Arch` and put `arch: A` first after any receiver. Lifetimes,
//!   other type and const parameters, and `where` bounds are forwarded.
//!   The macro supplies target attributes. Avoid adding `#[target_feature]`
//!   or forcing `#[inline(always)]` on the clones.
//! - `#[multiversion(prune)]` omits clones below the compile-time baseline.
//!   A scalar token can then run a more specialized body. A V3 baseline
//!   retains `X86V3SlowPdep`, while V4 uses one x86 clone. A NEON baseline
//!   on AArch64 omits the scalar clone.
//! - Issue one `Tier::dispatch` at the edge of the loop. Do not pay a
//!   function-pointer or `dyn` dispatch per record.
//! - Pack hot flag tests into bits `0..=30` so x86 can encode the mask as
//!   `imm32`. Counters that use `wrapping_add_top_field` sit at `HI == 63`.
//!
//! # Structural search (`ast-grep`)
//!
//! Search and audit with the syntax tree, not a text grep. The command form
//! is `ast-grep run -p '<pattern>' -l rust`. Invoke `ast-grep` directly:
//! on many Linux distributions `/usr/bin/sg` belongs to `shadow-utils`.
//!
//! ```text
//! ast-grep run -p 'unwrap()' -l rust
//! ast-grep run -p 'expect($$$ARGS)' -l rust
//! ast-grep run -p '#[target_feature($$$ARGS)]' -l rust
//! ast-grep run -p '$META &= $FLAG' -l rust
//! ast-grep run -p 'prefetchw' -l rust
//! ast-grep run -p 'PrefetchWrite' -l rust
//! ast-grep run -p 'core::arch::asm!($$$BODY)' -l rust
//! ast-grep run -p 'std::arch::asm!($$$BODY)' -l rust
//! ```
//!
//! Reject production hits of:
//!
//! - `.unwrap()` / `.expect()` on any path that can run per record.
//! - A bare `#[target_feature]` that did not come from `#[multiversion]`.
//! - `meta &= FLAG` or `meta &= pattern`. Clearing a flag is
//!   `meta &= !FLAG` (`FlagClear`). `&=` on a positive flag is not implemented.
//! - `prefetchw` / `PrefetchWrite` aimed at a line that is not private to this core.
//! - Inline `asm!` outside `uarch-arch` / `uarch-core` tier backends.
//!
//! Bit tests and updates go through `pattern!` / `patch!`, which expand to a
//! `const` chain on [`BitPattern`](crate::bits::BitPattern) /
//! [`BitPatch`](crate::bits::BitPatch). A runtime `&` of flags is the
//! fallback and still panics on conflict in every profile.
//!
//! # Predication
//!
//! Unpredictable, data-dependent choice:
//!
//! ```
//! use uarch::flow::predicate;
//!
//! let mixed = [true, false, true, true];
//! let mut acc = 0u64;
//! for (i, flag) in mixed.iter().enumerate() {
//!     let arm = predicate(*flag).select_register(i as u64, 0);
//!     acc = acc.wrapping_add(arm);
//! }
//! assert_eq!(acc, 5);
//! ```
//!
//! Predictable rejection stays a branch. `cold_path` only marks the rare arm:
//!
//! ```
//! use uarch::cold_path;
//!
//! fn accept(ready: bool, value: u64) -> u64 {
//!     if !ready {
//!         cold_path();
//!         return 0;
//!     }
//!     value
//! }
//!
//! assert_eq!(accept(true, 9), 9);
//! assert_eq!(accept(false, 9), 0);
//! ```
//!
//! # Bit layout
//!
//! Hot query flags occupy bits `0..=30`. A counter that needs `wrapping_add_top_field`
//! occupies a field with `HI == 63`. `pattern!` conflicts and out-of-range
//! constants fail in `const` evaluation. `wrapping_add_top_field` does not exist for any
//! other field.
//!
//! ```
//! use uarch::prelude::*;
//!
//! bitword! {
//!     pub struct TaskMeta(u64) {
//!         [0] pub READY,
//!         [1] pub ACTIVE,
//!         [8..=11] pub STATE: u8,
//!         [32..=63] pub SEQ: u32,
//!     }
//! }
//!
//! fn main() {
//!     let meta = TaskMeta::default();
//!     let idle = pattern!(TaskMeta { READY & !ACTIVE & STATE == 0 });
//!     assert!(!meta.matches(idle));
//!     let armed = meta.patch(patch!(TaskMeta { READY: true, STATE: 1, SEQ: 4 }));
//!     assert!(armed.matches(pattern!(TaskMeta { READY & STATE == 1 })));
//!     let next = armed.wrapping_add_top_field(TaskMeta::SEQ, 1u64);
//!     assert!(next.matches(pattern!(TaskMeta { SEQ == 5 & READY })));
//! }
//! ```
//!
//! Conflicting flags are rejected while the pattern is built:
//!
//! ```compile_fail
//! use uarch::prelude::*;
//!
//! bitword! {
//!     pub struct Meta(u64) {
//!         [0] pub READY,
//!     }
//! }
//!
//! fn main() {
//!     const BAD: uarch::bits::BitPattern<Meta> = pattern!(Meta { READY & !READY });
//!     let _ = BAD;
//! }
//! ```
//!
//! `&=` does not accept a positive flag:
//!
//! ```compile_fail
//! use uarch::prelude::*;
//!
//! bitword! {
//!     pub struct Meta(u64) {
//!         [0] pub READY,
//!     }
//! }
//!
//! fn main() {
//!     let mut meta = Meta::default();
//!     meta &= Meta::READY;
//! }
//! ```
//!
//! `wrapping_add_top_field` refuses a field that does not end at bit 63:
//!
//! ```compile_fail
//! use uarch::prelude::*;
//!
//! bitword! {
//!     pub struct Meta(u64) {
//!         [8..=11] pub STATE: u8,
//!         [32..=63] pub SEQ: u32,
//!     }
//! }
//!
//! fn main() {
//!     let meta = Meta::default();
//!     let _ = meta.wrapping_add_top_field(Meta::STATE, 1u64);
//! }
//! ```
//!
//! # Register passing
//!
//! `#[register_pass]` is `#[repr(C)]` plus a proof that every field is a
//! [`RegisterLeaf`](crate::layout::RegisterLeaf) and that the aggregate is either at
//! most 8 bytes or a 9..=16 byte pair of exactly two leaves. Three leaves
//! that happen to add up to 16 bytes still go through memory (`sret`).
//! The caller writes `Clone + Copy`; the macro checks `Copy` instead of
//! deriving it again. `#[register_pass(c_abi)]` is the `extern "C"` rule
//! (`size <= 16` and `align <= 8`) and is not the Rust ABI rule.
//!
//! ```
//! use uarch::register_pass;
//!
//! #[register_pass]
//! #[derive(Clone, Copy)]
//! struct Pair {
//!     left: u64,
//!     right: i64,
//! }
//!
//! let size = core::mem::size_of::<Pair>();
//! assert_eq!(size, 16);
//! ```
//!
//! Padding holes are rejected:
//!
//! ```compile_fail
//! use uarch::register_pass;
//!
//! #[register_pass]
//! #[derive(Clone, Copy)]
//! struct PadGap {
//!     head: u8,
//!     tail: u64,
//! }
//! ```
//!
//! Three leaves in 16 bytes are rejected:
//!
//! ```compile_fail
//! use uarch::register_pass;
//!
//! #[register_pass]
//! #[derive(Clone, Copy)]
//! struct ThreeLeaf {
//!     a: u64,
//!     b: u32,
//!     c: u32,
//! }
//! ```
//!
//! # What this crate does not do
//!
//! The facade re-exports. It does not probe CPUs, invent tokens, or run a
//! runtime. With the `detect` feature, `uarch::detect` checks host support
//! before issuing specialized arch tokens. `classify` returns a [`TierId`](crate::tiers::TierId)
//! and cannot be turned into a token.
//!
//! Build the hot path so a later `cargo xtask asm-check` / `mca-gate` can
//! see straight-line code: no per-record allocation, no `dyn`, no syscall,
//! no lock.
//!
//! # Execution-domain setup
//!
//! Configure affinity before detection and keep every thread using a token
//! in its audited domain. Detection leaves affinity unchanged. A singleton
//! Linux x86_64 mask allows direct CPUID and XGETBV checks. For multiple
//! CPUs the detector first tries `/dev/cpu/N/cpuid`. If a snapshot is missing,
//! it cross-checks trusted `/proc/cpuinfo` records against local CPUID and XCR0.
//! A successful cross-check yields `DomainEvidence::ProcCpuinfoCrossChecked`.
//! Without verified evidence, `CommonSubset` returns Scalar with
//! `DomainEvidence::UnverifiedFallback` and `RequireHomogeneous` fails.
//! A verified Scalar result keeps `degraded_to_scalar` false.
//!
//! The default `WidePolicy::Max256` caps x86 vector width at 256 bits.
//! `WidePolicy::Auto` requires V4 support and a recognized native preference
//! across all CPUs. Hypervisors make PEXT/PDEP cost unknown. For an otherwise
//! V3-capable guest, `UnknownPdep::Conservative` selects `X86V3SlowPdep`.
//! On Linux AArch64, `uarch::detect::hwcap::sve_supported` and
//! `uarch::detect::hwcap::sve2_supported` report process capabilities.
//! Dispatch still uses NEON or Scalar.
//!
//! ```
//! #[cfg(feature = "detect")]
//! {
//! use uarch::prelude::*;
//! let outcome: DetectOutcome = detect_with_evidence(DetectPolicy {
//!     wide: WidePolicy::Auto,
//!     ..DetectPolicy::default()
//! })?;
//! if outcome.evidence == DomainEvidence::UnverifiedFallback {
//!     assert_eq!(outcome.tier.id(), TierId::Scalar);
//!     assert!(outcome.degraded_to_scalar);
//! }
//! }
//! # Ok::<(), Box<dyn std::error::Error>>(())
//! ```
//!
//! Construct `BitFlag` and `BitField` descriptors exclusively through
//! `bitword!`. Its declarations check storage width, value width, and overlap.
//! `wrapping_add_top_field` requires `HI == 63`, the MSB of a 64-bit backing word.
