#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

use core::hint::black_box;
use core::mem::{align_of, offset_of, size_of};
use core::num::{NonZeroU32, NonZeroU64};
use serde::Serialize;
use std::collections::BTreeMap;
use uarch_core::arithmetic::{FastDivisorU32, FastDivisorU64, PowerOfTwo};
use uarch_core::bits::{BitError, BitPatch, BitPattern, Bitmap64};
use uarch_core::hash::{FNV1A64_OFFSET_BASIS, FNV1A64_PRIME, fnv1a64, fnv1a64_extend};
use uarch_core::layout::{CacheAligned, Isolated};
use uarch_core::mem::PoolIndex;
use uarch_core::text::FixedAscii;

uarch::bitword! {
    #[derive(Debug)]
    struct ParityWord(u64) {
        [0] READY,
        [1] BUSY,
        [8..=15] MODE: u8,
        [32..=63] COUNT: u32,
    }
}

#[derive(Serialize)]
struct FamilySummary {
    checked: usize,
    mismatches: usize,
}

#[derive(Serialize)]
struct Report {
    families: usize,
    mismatches: usize,
    checked_assertions: usize,
    per_family: BTreeMap<&'static str, FamilySummary>,
}

struct Tally {
    checked: usize,
    mismatches: usize,
}

impl Tally {
    fn new() -> Self {
        Self {
            checked: 0,
            mismatches: 0,
        }
    }

    fn check<T: PartialEq>(&mut self, const_val: T, runtime_val: T) {
        self.checked += 1;
        if const_val != runtime_val {
            self.mismatches += 1;
        }
    }

    fn into_summary(self) -> FamilySummary {
        FamilySummary {
            checked: self.checked,
            mismatches: self.mismatches,
        }
    }
}

const fn nz32(value: u32) -> NonZeroU32 {
    match NonZeroU32::new(value) {
        Some(v) => v,
        None => panic!("zero u32 divisor"),
    }
}

const fn nz64(value: u64) -> NonZeroU64 {
    match NonZeroU64::new(value) {
        Some(v) => v,
        None => panic!("zero u64 divisor"),
    }
}

const U32_DIVS: [u32; 8] = [1, 2, 3, 7, 10, 64, 97, u32::MAX];
const U32_NUMS: [u32; 8] = [0, 1, 7, 96, 97, 98, 123_456, u32::MAX];

#[derive(Clone, Copy, PartialEq, Eq)]
struct Div32Result {
    divisor: u32,
    pow2: bool,
    quot: u32,
    rem: u32,
    div_rem: (u32, u32),
    mult: bool,
}

const fn eval_u32(d: u32, n: u32) -> Div32Result {
    let fd = FastDivisorU32::new(nz32(d));
    Div32Result {
        divisor: fd.divisor().get(),
        pow2: fd.is_power_of_two(),
        quot: fd.div(n),
        rem: fd.rem(n),
        div_rem: fd.div_rem(n),
        mult: fd.is_multiple_of(n),
    }
}

const U32_TABLE: [[Div32Result; 8]; 8] = {
    let mut out = [[eval_u32(1, 0); 8]; 8];
    let mut i = 0;
    while i < U32_DIVS.len() {
        let mut j = 0;
        while j < U32_NUMS.len() {
            out[i][j] = eval_u32(U32_DIVS[i], U32_NUMS[j]);
            j += 1;
        }
        i += 1;
    }
    out
};

fn check_fast_divisor_u32() -> FamilySummary {
    let mut tally = Tally::new();
    for (i, &d) in U32_DIVS.iter().enumerate() {
        for (j, &n) in U32_NUMS.iter().enumerate() {
            let rt = eval_u32(black_box(d), black_box(n));
            tally.check(U32_TABLE[i][j], rt);
            tally.check(n / d, rt.quot);
            tally.check(n % d, rt.rem);
        }
    }
    tally.into_summary()
}

const U64_DIVS: [u64; 8] = [1, 2, 3, 7, 64, 97, 1000, u64::MAX];
const U64_NUMS: [u64; 8] = [0, 1, 63, 64, 97, 1_000_000, u64::MAX - 1, u64::MAX];

#[derive(Clone, Copy, PartialEq, Eq)]
struct Div64Result {
    divisor: u64,
    pow2: bool,
    quot: u64,
    rem: u64,
    div_rem: (u64, u64),
    quot_bl: u64,
    rem_bl: u64,
    div_rem_bl: (u64, u64),
    mult: bool,
}

const fn eval_u64(d: u64, n: u64) -> Div64Result {
    let fd = FastDivisorU64::new(nz64(d));
    Div64Result {
        divisor: fd.divisor().get(),
        pow2: fd.is_power_of_two(),
        quot: fd.div(n),
        rem: fd.rem(n),
        div_rem: fd.div_rem(n),
        quot_bl: fd.div_branchless(n),
        rem_bl: fd.rem_branchless(n),
        div_rem_bl: fd.div_rem_branchless(n),
        mult: fd.is_multiple_of(n),
    }
}

const U64_TABLE: [[Div64Result; 8]; 8] = {
    let mut out = [[eval_u64(1, 0); 8]; 8];
    let mut i = 0;
    while i < U64_DIVS.len() {
        let mut j = 0;
        while j < U64_NUMS.len() {
            out[i][j] = eval_u64(U64_DIVS[i], U64_NUMS[j]);
            j += 1;
        }
        i += 1;
    }
    out
};

fn check_fast_divisor_u64() -> FamilySummary {
    let mut tally = Tally::new();
    for (i, &d) in U64_DIVS.iter().enumerate() {
        for (j, &n) in U64_NUMS.iter().enumerate() {
            let rt = eval_u64(black_box(d), black_box(n));
            tally.check(U64_TABLE[i][j], rt);
            tally.check(n / d, rt.quot);
            tally.check(n / d, rt.quot_bl);
            tally.check(n % d, rt.rem);
            tally.check(n % d, rt.rem_bl);
        }
    }
    tally.into_summary()
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct BitWordResult {
    raw: u64,
    undeclared: bool,
    from_raw_some: bool,
    ready: bool,
    mode: u8,
    count: u32,
    wrapped_field: u64,
    wrapped_top: u64,
    try_patch_ok: Option<u64>,
    try_patch_overflow: bool,
}

const fn eval_bitword(raw: u64, mode: u64, delta_field: u64, delta_top: u64) -> BitWordResult {
    let w = ParityWord::new(raw);
    let patched = w.patch_raw(ParityWord::MODE, mode);
    let wrapped_field = patched.wrapping_add_field(ParityWord::MODE, delta_field);
    let wrapped_top = wrapped_field.wrapping_add_top_field(ParityWord::COUNT, delta_top);
    let try_ok = match w.try_patch(ParityWord::MODE, mode) {
        Ok(v) => Some(v.raw()),
        Err(_) => None,
    };
    let try_ovf = matches!(
        w.try_patch(ParityWord::MODE, 0x100),
        Err(BitError::ValueOverflow)
    );
    BitWordResult {
        raw: patched.raw(),
        undeclared: w.has_undeclared_bits(),
        from_raw_some: ParityWord::try_from_raw(raw).is_some(),
        ready: patched.test(ParityWord::READY),
        mode: patched.get(ParityWord::MODE),
        count: wrapped_top.get(ParityWord::COUNT),
        wrapped_field: wrapped_field.raw(),
        wrapped_top: wrapped_top.raw(),
        try_patch_ok: try_ok,
        try_patch_overflow: try_ovf,
    }
}

const BITWORD_SAMPLES: [(u64, u64, u64, u64); 4] = [
    (0, 0x5A, 0x10, 1),
    (0xFFFF_FFFF_0000_0301, 0xFF, 2, 3),
    (1u64 << 20, 0x07, 0xFE, 0xFFFF_FFFF),
    (ParityWord::USED_MASK, 0x00, 1, 1),
];

const BITWORD_TABLE: [BitWordResult; 4] = [
    eval_bitword(
        BITWORD_SAMPLES[0].0,
        BITWORD_SAMPLES[0].1,
        BITWORD_SAMPLES[0].2,
        BITWORD_SAMPLES[0].3,
    ),
    eval_bitword(
        BITWORD_SAMPLES[1].0,
        BITWORD_SAMPLES[1].1,
        BITWORD_SAMPLES[1].2,
        BITWORD_SAMPLES[1].3,
    ),
    eval_bitword(
        BITWORD_SAMPLES[2].0,
        BITWORD_SAMPLES[2].1,
        BITWORD_SAMPLES[2].2,
        BITWORD_SAMPLES[2].3,
    ),
    eval_bitword(
        BITWORD_SAMPLES[3].0,
        BITWORD_SAMPLES[3].1,
        BITWORD_SAMPLES[3].2,
        BITWORD_SAMPLES[3].3,
    ),
];

fn check_bitword() -> FamilySummary {
    let mut tally = Tally::new();
    for (i, &(raw, mode, df, dt)) in BITWORD_SAMPLES.iter().enumerate() {
        let rt = eval_bitword(
            black_box(raw),
            black_box(mode),
            black_box(df),
            black_box(dt),
        );
        tally.check(BITWORD_TABLE[i], rt);
    }
    tally.into_summary()
}

const PATTERN_CONST: BitPattern<ParityWord> =
    uarch::pattern!(ParityWord { READY & !BUSY & MODE == 0x2A });
const PATTERN_COMBINE_MASK: u64 = PATTERN_CONST
    .and(BitPattern::ANY.and_eq(ParityWord::COUNT, 9))
    .mask();
const PATTERN_COMBINE_EXP: u64 = PATTERN_CONST
    .and(BitPattern::ANY.and_eq(ParityWord::COUNT, 9))
    .expected();
const PATTERN_CONFLICT_ERR: bool = matches!(
    PATTERN_CONST.try_and(BitPattern::ANY.and_flag(ParityWord::BUSY)),
    Err(BitError::Conflict)
);
const PATTERN_INPUTS: [u64; 4] = [
    0x0000_0009_0000_2A01,
    0x0000_0009_0000_2A03,
    0x0000_0009_0000_2B01,
    0x0000_0000_0000_2A01,
];
const PATTERN_MATCHES: [bool; 4] = [
    PATTERN_CONST.matches(PATTERN_INPUTS[0]),
    PATTERN_CONST.matches(PATTERN_INPUTS[1]),
    PATTERN_CONST.matches(PATTERN_INPUTS[2]),
    PATTERN_CONST.matches(PATTERN_INPUTS[3]),
];

fn check_bit_pattern() -> FamilySummary {
    let mut tally = Tally::new();
    let rt_pat = BitPattern::<ParityWord>::ANY
        .and_flag(black_box(ParityWord::READY))
        .and_not(black_box(ParityWord::BUSY))
        .and_eq(black_box(ParityWord::MODE), black_box(0x2A));
    tally.check(PATTERN_CONST.mask(), rt_pat.mask());
    tally.check(PATTERN_CONST.expected(), rt_pat.expected());
    let rt_combined =
        rt_pat.and(BitPattern::ANY.and_eq(black_box(ParityWord::COUNT), black_box(9)));
    tally.check(PATTERN_COMBINE_MASK, rt_combined.mask());
    tally.check(PATTERN_COMBINE_EXP, rt_combined.expected());
    let rt_conflict = matches!(
        rt_pat.try_and(BitPattern::ANY.and_flag(black_box(ParityWord::BUSY))),
        Err(BitError::Conflict)
    );
    tally.check(PATTERN_CONFLICT_ERR, rt_conflict);
    for (i, &word) in PATTERN_INPUTS.iter().enumerate() {
        let rt_match = ParityWord::new(black_box(word)).matches(black_box(rt_pat));
        tally.check(PATTERN_MATCHES[i], rt_match);
    }
    tally.into_summary()
}

const PATCH_CONST: BitPatch<ParityWord> = uarch::patch!(ParityWord {
    READY: true,
    BUSY: false,
    MODE: 0x3C,
});
const PATCH_SECOND: BitPatch<ParityWord> = BitPatch::EMPTY
    .with_flag(ParityWord::BUSY, true)
    .with_field(ParityWord::COUNT, 7);
const PATCH_THEN: BitPatch<ParityWord> = PATCH_CONST.then(PATCH_SECOND);
const PATCH_CONFLICT_ERR: bool = matches!(
    PATCH_CONST.try_and(BitPatch::EMPTY.with_flag(ParityWord::READY, false)),
    Err(BitError::Conflict)
);
const PATCH_INPUTS: [u64; 3] = [0, 0xFFFF_FFFF_FFFF_FFFF, 0x0000_0001_0000_0002];
const PATCH_APPLIED: [(u64, u64); 3] = [
    (
        PATCH_CONST.apply(PATCH_INPUTS[0]),
        PATCH_THEN.apply(PATCH_INPUTS[0]),
    ),
    (
        PATCH_CONST.apply(PATCH_INPUTS[1]),
        PATCH_THEN.apply(PATCH_INPUTS[1]),
    ),
    (
        PATCH_CONST.apply(PATCH_INPUTS[2]),
        PATCH_THEN.apply(PATCH_INPUTS[2]),
    ),
];

fn check_bit_patch() -> FamilySummary {
    let mut tally = Tally::new();
    let rt_patch = BitPatch::<ParityWord>::EMPTY
        .with_flag(black_box(ParityWord::READY), black_box(true))
        .with_flag(black_box(ParityWord::BUSY), black_box(false))
        .with_field(black_box(ParityWord::MODE), black_box(0x3C));
    tally.check(PATCH_CONST.clear_mask(), rt_patch.clear_mask());
    tally.check(PATCH_CONST.value_bits(), rt_patch.value_bits());
    let rt_second = BitPatch::<ParityWord>::EMPTY
        .with_flag(black_box(ParityWord::BUSY), black_box(true))
        .with_field(black_box(ParityWord::COUNT), black_box(7));
    let rt_then = rt_patch.then(rt_second);
    tally.check(PATCH_THEN.clear_mask(), rt_then.clear_mask());
    tally.check(PATCH_THEN.value_bits(), rt_then.value_bits());
    let rt_conflict = matches!(
        rt_patch.try_and(BitPatch::EMPTY.with_flag(black_box(ParityWord::READY), black_box(false))),
        Err(BitError::Conflict)
    );
    tally.check(PATCH_CONFLICT_ERR, rt_conflict);
    for (i, &raw) in PATCH_INPUTS.iter().enumerate() {
        let a = rt_patch.apply(black_box(raw));
        let b = rt_then.apply(black_box(raw));
        tally.check(PATCH_APPLIED[i], (a, b));
    }
    tally.into_summary()
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct BitmapResult {
    empty: bool,
    ones: u32,
    bit7: bool,
    with_bit5: u64,
    without_bit7: u64,
    lowest: Option<u32>,
    highest: Option<u32>,
    lowest_zero: Option<u32>,
    popped: (Option<u32>, u64),
    next_from_4: Option<u32>,
    prev_from_40: Option<u32>,
    low_mask_12: u64,
}

const fn eval_bitmap(raw: u64) -> BitmapResult {
    let bm = Bitmap64::new(raw);
    let mut mut_bm = bm;
    let first = mut_bm.pop_lowest_one();
    BitmapResult {
        empty: bm.is_empty(),
        ones: bm.count_ones(),
        bit7: bm.test(7),
        with_bit5: bm.set(5).raw(),
        without_bit7: bm.clear(7).raw(),
        lowest: bm.lowest_one_index(),
        highest: bm.highest_one_index(),
        lowest_zero: bm.lowest_zero_index(),
        popped: (first, mut_bm.raw()),
        next_from_4: bm.next_one_from(4),
        prev_from_40: bm.prev_one_from(40),
        low_mask_12: Bitmap64::low_mask(12),
    }
}

const BITMAP_SAMPLES: [u64; 5] = [
    Bitmap64::EMPTY.raw(),
    Bitmap64::FULL.raw(),
    0x8000_0000_0000_0081,
    0x0000_00FF_0000_0010,
    0x5555_5555_5555_5555,
];
const BITMAP_TABLE: [BitmapResult; 5] = [
    eval_bitmap(BITMAP_SAMPLES[0]),
    eval_bitmap(BITMAP_SAMPLES[1]),
    eval_bitmap(BITMAP_SAMPLES[2]),
    eval_bitmap(BITMAP_SAMPLES[3]),
    eval_bitmap(BITMAP_SAMPLES[4]),
];

fn check_bitmap64() -> FamilySummary {
    let mut tally = Tally::new();
    for (i, &raw) in BITMAP_SAMPLES.iter().enumerate() {
        let rt = eval_bitmap(black_box(raw));
        tally.check(BITMAP_TABLE[i], rt);
    }
    const UNION_C: u64 = Bitmap64::new(0xF0).union(Bitmap64::new(0x0F)).raw();
    const INTER_C: u64 = Bitmap64::new(0xF3).intersection(Bitmap64::new(0x3F)).raw();
    const DIFF_C: u64 = Bitmap64::new(0xF3).difference(Bitmap64::new(0x0F)).raw();
    tally.check(
        UNION_C,
        Bitmap64::new(black_box(0xF0))
            .union(Bitmap64::new(black_box(0x0F)))
            .raw(),
    );
    tally.check(
        INTER_C,
        Bitmap64::new(black_box(0xF3))
            .intersection(Bitmap64::new(black_box(0x3F)))
            .raw(),
    );
    tally.check(
        DIFF_C,
        Bitmap64::new(black_box(0xF3))
            .difference(Bitmap64::new(black_box(0x0F)))
            .raw(),
    );
    tally.into_summary()
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Pow2Result {
    value: usize,
    mask: u64,
    wrap: u64,
    div: u64,
    rem: u64,
    mult: bool,
    align_down: u64,
    align_off: u64,
    align_up: Option<u64>,
}

const fn eval_pow2_64(n: u64) -> Pow2Result {
    Pow2Result {
        value: PowerOfTwo::<6>::VALUE,
        mask: PowerOfTwo::<6>::MASK_U64,
        wrap: PowerOfTwo::<6>::wrap_u64(n),
        div: PowerOfTwo::<6>::div_u64(n),
        rem: PowerOfTwo::<6>::rem_u64(n),
        mult: PowerOfTwo::<6>::is_multiple_of_u64(n),
        align_down: PowerOfTwo::<6>::align_down_u64(n),
        align_off: PowerOfTwo::<6>::alignment_offset_u64(n),
        align_up: PowerOfTwo::<6>::checked_align_up_u64(n),
    }
}

const POW2_SAMPLES: [u64; 6] = [0, 1, 63, 64, 65, u64::MAX];
const POW2_TABLE: [Pow2Result; 6] = [
    eval_pow2_64(POW2_SAMPLES[0]),
    eval_pow2_64(POW2_SAMPLES[1]),
    eval_pow2_64(POW2_SAMPLES[2]),
    eval_pow2_64(POW2_SAMPLES[3]),
    eval_pow2_64(POW2_SAMPLES[4]),
    eval_pow2_64(POW2_SAMPLES[5]),
];

fn check_power_of_two() -> FamilySummary {
    let mut tally = Tally::new();
    for (i, &n) in POW2_SAMPLES.iter().enumerate() {
        tally.check(POW2_TABLE[i], eval_pow2_64(black_box(n)));
    }
    const USIZE_ALIGN: (usize, Option<usize>) = (
        PowerOfTwo::<12>::align_down_usize(8193),
        PowerOfTwo::<12>::checked_align_up_usize(8193),
    );
    tally.check(
        USIZE_ALIGN,
        (
            PowerOfTwo::<12>::align_down_usize(black_box(8193)),
            PowerOfTwo::<12>::checked_align_up_usize(black_box(8193)),
        ),
    );
    tally.into_summary()
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct AsciiResult {
    try_ok: Option<[u8; 8]>,
    trunc_bytes: [u8; 8],
    len: usize,
    empty: bool,
    hash: u64,
}

const fn eval_ascii(input: &[u8]) -> AsciiResult {
    let try_ok = match FixedAscii::<8>::try_from_bytes(input) {
        Some(v) => Some(v.0),
        None => None,
    };
    let trunc = FixedAscii::<8>::from_bytes_truncating(input);
    AsciiResult {
        try_ok,
        trunc_bytes: trunc.0,
        len: trunc.len(),
        empty: trunc.is_empty(),
        hash: trunc.fnv1a64(),
    }
}

const ASCII_OK: AsciiResult = eval_ascii(b"UARCH_64");
const ASCII_SHORT: AsciiResult = eval_ascii(b"CPU");
const ASCII_NUL: AsciiResult = eval_ascii(b"AB\0CD");
const ASCII_NON_ASCII: AsciiResult = eval_ascii(b"OK\xFFZ");
const ASCII_LONG: AsciiResult = eval_ascii(b"0123456789");
const ASCII_EMPTY: AsciiResult = eval_ascii(b"");

fn check_fixed_ascii() -> FamilySummary {
    let mut tally = Tally::new();
    let cases: [(&[u8], AsciiResult); 6] = [
        (b"UARCH_64", ASCII_OK),
        (b"CPU", ASCII_SHORT),
        (b"AB\0CD", ASCII_NUL),
        (b"OK\xFFZ", ASCII_NON_ASCII),
        (b"0123456789", ASCII_LONG),
        (b"", ASCII_EMPTY),
    ];
    for (input, expected) in cases {
        tally.check(expected, eval_ascii(black_box(input)));
    }
    tally.into_summary()
}

const FNV_EMPTY: u64 = fnv1a64(b"");
const FNV_SHORT: u64 = fnv1a64(b"uarch-rs");
const FNV_SPLIT: u64 = fnv1a64_extend(fnv1a64(b"uarch"), b"-rs");
const FNV_EXPLICIT: u64 = fnv1a64_extend(FNV1A64_OFFSET_BASIS, b"a");
const FNV_ONE_MANUAL: u64 = (FNV1A64_OFFSET_BASIS ^ b'a' as u64).wrapping_mul(FNV1A64_PRIME);

fn check_fnv1a64() -> FamilySummary {
    let mut tally = Tally::new();
    tally.check(FNV_EMPTY, fnv1a64(black_box(b"".as_slice())));
    tally.check(FNV_SHORT, fnv1a64(black_box(b"uarch-rs".as_slice())));
    tally.check(
        FNV_SPLIT,
        fnv1a64_extend(
            fnv1a64(black_box(b"uarch".as_slice())),
            black_box(b"-rs".as_slice()),
        ),
    );
    tally.check(FNV_SHORT, FNV_SPLIT);
    tally.check(
        FNV_EXPLICIT,
        fnv1a64_extend(black_box(FNV1A64_OFFSET_BASIS), black_box(b"a".as_slice())),
    );
    tally.check(FNV_ONE_MANUAL, fnv1a64(black_box(b"a".as_slice())));
    tally.into_summary()
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct LayoutMetaResult {
    ca_size: usize,
    ca_align: usize,
    ca_off: usize,
    ca_val: u64,
    iso_size: usize,
    iso_align: usize,
    iso_off: usize,
    iso_val: u64,
    idx_none: bool,
    idx_slot: Option<u32>,
    opt_idx_size: usize,
}

const fn eval_layout_meta(val: u64, slot: u32) -> LayoutMetaResult {
    let ca = CacheAligned::new(val);
    let iso = Isolated::new(val.wrapping_add(1));
    let idx_slot = match PoolIndex::<u64>::new(slot) {
        Some(idx) => Some(idx.slot()),
        None => None,
    };
    LayoutMetaResult {
        ca_size: size_of::<CacheAligned<u64>>(),
        ca_align: align_of::<CacheAligned<u64>>(),
        ca_off: offset_of!(CacheAligned<u64>, value),
        ca_val: *ca.get(),
        iso_size: size_of::<Isolated<u64>>(),
        iso_align: align_of::<Isolated<u64>>(),
        iso_off: offset_of!(Isolated<u64>, value),
        iso_val: *iso.get(),
        idx_none: PoolIndex::<u64>::new(0).is_none(),
        idx_slot,
        opt_idx_size: size_of::<Option<PoolIndex<u64>>>(),
    }
}

const LAYOUT_META_A: LayoutMetaResult = eval_layout_meta(42, 7);
const LAYOUT_META_B: LayoutMetaResult = eval_layout_meta(u64::MAX, 0);

fn check_layout_metadata() -> FamilySummary {
    let mut tally = Tally::new();
    tally.check(LAYOUT_META_A, eval_layout_meta(black_box(42), black_box(7)));
    tally.check(
        LAYOUT_META_B,
        eval_layout_meta(black_box(u64::MAX), black_box(0)),
    );
    tally.check(64, LAYOUT_META_A.ca_size);
    tally.check(64, LAYOUT_META_A.ca_align);
    tally.check(128, LAYOUT_META_A.iso_size);
    tally.check(128, LAYOUT_META_A.iso_align);
    tally.check(4, LAYOUT_META_A.opt_idx_size);
    tally.into_summary()
}

fn main() {
    let mut per_family = BTreeMap::new();
    per_family.insert("FastDivisorU32", check_fast_divisor_u32());
    per_family.insert("FastDivisorU64", check_fast_divisor_u64());
    per_family.insert("BitWord", check_bitword());
    per_family.insert("BitPattern", check_bit_pattern());
    per_family.insert("BitPatch", check_bit_patch());
    per_family.insert("Bitmap64", check_bitmap64());
    per_family.insert("PowerOfTwo", check_power_of_two());
    per_family.insert("FixedAscii", check_fixed_ascii());
    per_family.insert("Fnv1a64", check_fnv1a64());
    per_family.insert("LayoutMetadata", check_layout_metadata());

    let mismatches: usize = per_family.values().map(|s| s.mismatches).sum();
    let checked_assertions: usize = per_family.values().map(|s| s.checked).sum();
    let report = Report {
        families: per_family.len(),
        mismatches,
        checked_assertions,
        per_family,
    };

    match sonic_rs::to_string_pretty(&report) {
        Ok(json) => println!("{json}"),
        Err(err) => {
            eprintln!("failed to serialize const parity report: {err}");
            std::process::exit(1);
        }
    }
    if mismatches != 0 {
        std::process::exit(1);
    }
}
