//! Audit symbols for predicate select and cold hints.

use uarch_core::flow::{cold_path, predicate};

// Keep the boolean-input control separate from the comparison probe.
#[unsafe(no_mangle)]
#[inline(never)]
pub fn flow_select_register_u64(cond: bool, if_true: u64, if_false: u64) -> u64 {
    predicate(cond).select_register(if_true, if_false)
}

/// Expose the comparison so the gate can detect redundant flag materialization.
#[unsafe(no_mangle)]
#[inline(never)]
pub fn flow_select_register_cmp_u64(left: u64, right: u64, if_true: u64, if_false: u64) -> u64 {
    predicate(left < right).select_register(if_true, if_false)
}

// Identical lowering otherwise aliases the two independently audited symbols.
// SAFETY: Only executable code is placed in this dedicated text section.
#[cfg_attr(target_vendor = "apple", unsafe(link_section = "__TEXT,__flow_select"))]
#[cfg_attr(
    not(target_vendor = "apple"),
    unsafe(link_section = ".text.flow_select_u64")
)]
#[unsafe(no_mangle)]
#[inline(never)]
pub fn flow_select_u64(cond: bool, if_true: u64, if_false: u64) -> u64 {
    predicate(cond).select(if_true, if_false)
}

// Monomorphic symbol so a cold edge can be placed in `.text.unlikely.*`.
#[unsafe(no_mangle)]
#[inline(never)]
#[cold]
pub fn flow_cold_path(value: u64) -> u64 {
    cold_path();
    value
}

/// Concrete branch-weight evidence for the stable likely hint.
#[unsafe(no_mangle)]
#[inline(never)]
pub fn flow_likely(condition: bool, value: u64) -> u64 {
    if uarch_core::flow::likely(condition) {
        core::hint::black_box(value).wrapping_add(1)
    } else {
        core::hint::black_box(value.wrapping_mul(7))
    }
}

/// Concrete branch-weight evidence for the stable unlikely hint.
// Distinct arithmetic preserves independent controls after LLVM function merging.
#[unsafe(no_mangle)]
#[inline(never)]
pub fn flow_unlikely(condition: bool, value: u64) -> u64 {
    if uarch_core::flow::unlikely(condition) {
        core::hint::black_box(value).wrapping_add(1)
    } else {
        core::hint::black_box(value.wrapping_mul(11))
    }
}
