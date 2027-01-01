#![no_std]

use core::mem::{align_of, size_of};
use core::num::NonZeroU64;
use uarch_arch::{Arch, Scalar};
use uarch_core::arithmetic::{FastDivisorU64, PowerOfTwo};
use uarch_core::bits::{BitPatch, BitPattern, Bitmap64};
use uarch_core::flow::predicate;
use uarch_core::layout::{CacheAligned, Isolated};
use uarch_tiers::TierId;

uarch_core::bitword! {
    pub struct NoStdWord(u64) {
        [0] pub READY,
        [1] pub BUSY,
        [8..=15] pub KIND: u8,
        [32..=63] pub SEQ: u32,
    }
}

const _: () = {
    assert!(size_of::<CacheAligned<u64>>() == 64);
    assert!(align_of::<CacheAligned<u64>>() == 64);
    assert!(size_of::<Isolated<u64>>() == 128);
    assert!(align_of::<Isolated<u64>>() == 128);
};

const FIXED_DIV: FastDivisorU64 = FastDivisorU64::new(NonZeroU64::MIN.saturating_add(96));
const HOT_PATTERN: BitPattern<NoStdWord> = BitPattern::ANY
    .and_flag(NoStdWord::READY)
    .and_not(NoStdWord::BUSY);
const HOT_PATCH: BitPatch<NoStdWord> = BitPatch::EMPTY
    .with_flag(NoStdWord::READY, true)
    .with_field(NoStdWord::KIND, 5);

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_tier_id_tag() -> u8 {
    let compiled = TierId::compiled() as u8;
    let label_len = TierId::Scalar.as_str().len() as u8;
    compiled ^ label_len
}

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_fast_div_u64(dividend: u64) -> u64 {
    FIXED_DIV.div_branchless(dividend)
}

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_bitword_step(raw: u64) -> u64 {
    let word = NoStdWord::new(raw);
    let updated = word
        .patch(HOT_PATCH)
        .wrapping_add_top_field(NoStdWord::SEQ, 1);
    predicate(word.matches(HOT_PATTERN)).select_register(updated.raw(), word.raw())
}

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_bitmap64_step(raw: u64) -> u64 {
    let mut bitmap = Bitmap64::new(raw);
    let lowest = bitmap.pop_lowest_one().unwrap_or(64) as u64;
    let count = bitmap.count_ones() as u64;
    bitmap.raw() ^ lowest ^ count
}

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_power_of_two_align(value: u64) -> u64 {
    PowerOfTwo::<6>::align_down_u64(value) ^ PowerOfTwo::<6>::alignment_offset_u64(value)
}

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_predicate_select(cond: bool, if_true: u64, if_false: u64) -> u64 {
    predicate(cond).select_register(if_true, if_false)
}

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_layout_wrappers(value: u64) -> u64 {
    let aligned = CacheAligned::new(value);
    let isolated = Isolated::new(value.wrapping_add(7));
    (*aligned.get()).wrapping_add(*isolated.get())
}

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn nostd_arch_scalar_gather(value: u64, mask: u64) -> u64 {
    Scalar::new().bit_gather(value, mask)
}
