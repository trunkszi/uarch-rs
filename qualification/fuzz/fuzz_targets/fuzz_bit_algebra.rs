#![no_main]

use libfuzzer_sys::fuzz_target;
use uarch_core::arithmetic::PowerOfTwo;
use uarch_core::bits::{BitError, BitPatch, BitPattern, Bitmap64};
use uarch_core::flow::predicate;
use uarch_core::{bitword, ilp_all, ilp_any};

bitword! {
    #[derive(Debug)]
    struct FuzzWord(u64) {
        [0] READY,
        [1] BUSY,
        [6] DIRTY,
        [8..=15] KIND: u8,
        [16..=31] EPOCH: u16,
        [32..=63] SEQ: u32,
    }
}

fuzz_target!(|data: &[u8]| {
    if data.len() < 16 {
        return;
    }
    let raw = u64::from_le_bytes([
        data[0], data[1], data[2], data[3], data[4], data[5], data[6], data[7],
    ]);
    let aux = u64::from_le_bytes([
        data[8], data[9], data[10], data[11], data[12], data[13], data[14], data[15],
    ]);

    let mut word = FuzzWord::new(raw);
    assert_eq!(word.test(FuzzWord::READY), (raw & 1) != 0);
    assert_eq!(word.test(FuzzWord::BUSY), (raw & 2) != 0);
    assert_eq!(word.test(FuzzWord::DIRTY), (raw & (1 << 6)) != 0);
    assert_eq!(word.get(FuzzWord::KIND), ((raw >> 8) & 0xff) as u8);
    assert_eq!(word.get(FuzzWord::EPOCH), ((raw >> 16) & 0xffff) as u16);
    assert_eq!(word.get(FuzzWord::SEQ), (raw >> 32) as u32);

    let kind = (aux & 0xff) as u8;
    let epoch = ((aux >> 8) & 0xffff) as u16;
    let delta = (aux >> 32) as u32;
    let set_ready = (aux & (1 << 24)) != 0;

    let pat = (FuzzWord::READY & !FuzzWord::BUSY).and_eq(FuzzWord::KIND, u64::from(kind));
    let expected_match = (raw & 1) != 0 && (raw & 2) == 0 && ((raw >> 8) & 0xff) == u64::from(kind);
    assert_eq!(word.matches(pat), expected_match);

    let conflict_pat = BitPattern::ANY
        .and_flag(FuzzWord::READY)
        .try_and(BitPattern::ANY.and_not(FuzzWord::READY));
    assert_eq!(conflict_pat, Err(BitError::Conflict));

    let patch = BitPatch::EMPTY
        .with_flag(FuzzWord::READY, set_ready)
        .with_field(FuzzWord::KIND, u64::from(kind))
        .then(FuzzWord::EPOCH.patch(epoch));
    let patched = word.patch(patch);
    let expected_raw = (raw & !(1u64 | (0xffu64 << 8) | (0xffffu64 << 16)))
        | u64::from(set_ready)
        | (u64::from(kind) << 8)
        | (u64::from(epoch) << 16);
    assert_eq!(patched.raw(), expected_raw);

    let conflict_patch = BitPatch::EMPTY
        .with_flag(FuzzWord::BUSY, true)
        .try_and(BitPatch::EMPTY.with_flag(FuzzWord::BUSY, false));
    assert_eq!(conflict_patch, Err(BitError::Conflict));

    let top = word.wrapping_add_top_field(FuzzWord::SEQ, u64::from(delta));
    let expected_top =
        (raw & 0xffff_ffff) | (u64::from(((raw >> 32) as u32).wrapping_add(delta)) << 32);
    assert_eq!(top.raw(), expected_top);

    let mid = word.wrapping_add_field(FuzzWord::KIND, u64::from(delta & 0xff));
    let expected_mid =
        (raw & !(0xffu64 << 8)) | (u64::from(((raw >> 8) as u8).wrapping_add(delta as u8)) << 8);
    assert_eq!(mid.raw(), expected_mid);

    word |= FuzzWord::READY | FuzzWord::DIRTY;
    assert!(word.test(FuzzWord::READY) && word.test(FuzzWord::DIRTY));
    word &= !FuzzWord::READY;
    assert!(!word.test(FuzzWord::READY));

    let mut bm = Bitmap64::new(raw);
    assert_eq!(bm.count_ones(), raw.count_ones());
    assert_eq!(bm.is_empty(), raw == 0);
    let bit = (aux & 63) as u32;
    assert_eq!(bm.test(bit), ((raw >> bit) & 1) != 0);
    assert_eq!(bm.set(bit).raw(), raw | (1u64 << bit));
    assert_eq!(bm.clear(bit).raw(), raw & !(1u64 << bit));
    let mut rebuilt = 0u64;
    let mut popped = 0u32;
    while let Some(idx) = bm.pop_lowest_one() {
        rebuilt |= 1u64 << idx;
        popped += 1;
    }
    assert_eq!(rebuilt, raw);
    assert_eq!(popped, raw.count_ones());
    assert!(bm.is_empty());

    assert_eq!(PowerOfTwo::<6>::div_u64(raw), raw / 64);
    assert_eq!(PowerOfTwo::<6>::rem_u64(raw), raw % 64);
    assert_eq!(PowerOfTwo::<6>::align_down_u64(raw), (raw / 64) * 64);
    let rem6 = raw % 64;
    assert_eq!(
        PowerOfTwo::<6>::alignment_offset_u64(raw),
        if rem6 == 0 { 0 } else { 64 - rem6 }
    );
    assert_eq!(
        PowerOfTwo::<6>::checked_align_up_u64(raw),
        raw.checked_add(63).map(|s| (s / 64) * 64)
    );
    assert_eq!(PowerOfTwo::<12>::div_u64(raw), raw / 4096);
    assert_eq!(PowerOfTwo::<12>::rem_u64(raw), raw % 4096);

    let c0 = (aux & 1) != 0;
    let c1 = (aux & 2) != 0;
    let c2 = (aux & 4) != 0;
    let p = predicate(c0);
    assert_eq!(p.select(raw, aux), if c0 { raw } else { aux });
    assert_eq!(p.select_register(raw, aux), if c0 { raw } else { aux });
    assert_eq!(
        p.select_sign_i64(raw as i64),
        if c0 {
            raw as i64
        } else {
            (raw as i64).wrapping_neg()
        }
    );
    assert_eq!(p * raw, if c0 { raw } else { 0 });
    assert_eq!(ilp_all!(c0, c1, c2), c0 && c1 && c2);
    assert_eq!(ilp_any!(c0, c1, c2), c0 || c1 || c2);
});
