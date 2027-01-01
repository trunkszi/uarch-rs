#![no_main]

use libfuzzer_sys::fuzz_target;
use uarch_core::hash::{fnv1a64, fnv1a64_extend};
use uarch_core::mem::{L1, Pool, PoolIndex};
use uarch_core::text::FixedAscii;

fn check_fixed_ascii<const N: usize>(bytes: &[u8]) {
    let valid_exact = bytes.len() <= N && bytes.iter().all(|&b| b != 0 && b <= 0x7f);
    let tried = FixedAscii::<N>::try_from_bytes(bytes);
    assert_eq!(tried.is_some(), valid_exact);
    if let Some(exact) = tried {
        assert_eq!(exact.len(), bytes.len());
        assert_eq!(exact.as_trimmed_bytes(), bytes);
        assert_eq!(exact.as_str().as_bytes(), bytes);
        assert_eq!(exact.fnv1a64(), fnv1a64(bytes));
    }

    let trunc = FixedAscii::<N>::from_bytes_truncating(bytes);
    let expected_len = bytes
        .iter()
        .take(N)
        .take_while(|&&b| b != 0 && b <= 0x7f)
        .count();
    assert_eq!(trunc.len(), expected_len);
    assert_eq!(trunc.is_empty(), expected_len == 0);
    assert_eq!(trunc.as_trimmed_bytes(), &bytes[..expected_len]);
    assert_eq!(trunc.as_str().as_bytes(), &bytes[..expected_len]);
    assert_eq!(trunc.fnv1a64(), fnv1a64(&bytes[..expected_len]));
}

fuzz_target!(|data: &[u8]| {
    assert!(PoolIndex::<u64>::new(0).is_none());

    let mut bad_storage = [0u64; 63];
    assert!(Pool::<u64, 6>::new(&mut bad_storage).is_err());

    let mut storage = [0u64; 64];
    let mut reference = [0u64; 64];
    let Ok(mut pool) = Pool::<u64, 6>::new(&mut storage) else {
        panic!("64-slot storage must build Pool<u64, 6>");
    };

    for chunk in data.chunks(4) {
        let op = chunk[0];
        let slot_lo = chunk.get(1).copied().unwrap_or(0);
        let slot_hi = chunk.get(2).copied().unwrap_or(0);
        let val = u64::from(chunk.get(3).copied().unwrap_or(0));
        let slot = u32::from(slot_lo) | (u32::from(slot_hi & 1) << 8);
        let Some(index) = PoolIndex::<u64>::new(slot) else {
            continue;
        };
        assert_eq!(index.slot(), slot);
        let slot_usize = slot as usize;
        match op & 3 {
            0 => {
                let got = pool.get(index).copied();
                let exp = if slot_usize < 64 {
                    Some(reference[slot_usize])
                } else {
                    None
                };
                assert_eq!(got, exp);
            }
            1 => {
                if let Some(cell) = pool.get_mut(index) {
                    assert!(slot_usize < 64);
                    *cell = val;
                    reference[slot_usize] = val;
                } else {
                    assert!(slot_usize >= 64);
                }
            }
            2 => {
                let masked = slot_usize & 63;
                assert_eq!(*pool.get_masked(index), reference[masked]);
                pool.prefetch_read::<L1>(index);
            }
            _ => {
                let masked = slot_usize & 63;
                *pool.get_masked_mut(index) = val;
                reference[masked] = val;
            }
        }
    }

    check_fixed_ascii::<16>(data);
    check_fixed_ascii::<32>(data);
    if !data.is_empty() {
        let mid = usize::from(data[0]) % (data.len() + 1);
        let combined = fnv1a64_extend(fnv1a64(&data[..mid]), &data[mid..]);
        assert_eq!(combined, fnv1a64(data));
    }
});
