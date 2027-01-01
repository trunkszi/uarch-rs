#![no_main]

use core::num::{NonZeroU32, NonZeroU64};
use libfuzzer_sys::fuzz_target;
use uarch_core::arithmetic::{FastDivisorU32, FastDivisorU64};

fn check_u64(d_raw: u64, n: u64) {
    let Some(nz) = NonZeroU64::new(d_raw) else {
        return;
    };
    let fd = FastDivisorU64::new(nz);
    let q = n / d_raw;
    let r = n % d_raw;
    assert_eq!(fd.divisor(), nz);
    assert_eq!(fd.is_power_of_two(), d_raw.is_power_of_two());
    assert_eq!(fd.div(n), q);
    assert_eq!(fd.rem(n), r);
    assert_eq!(fd.div_rem(n), (q, r));
    assert_eq!(fd.div_branchless(n), q);
    assert_eq!(fd.rem_branchless(n), r);
    assert_eq!(fd.div_rem_branchless(n), (q, r));
    assert_eq!(fd.is_multiple_of(n), r == 0);
}

fn check_u32(d_raw: u32, n: u32) {
    let Some(nz) = NonZeroU32::new(d_raw) else {
        return;
    };
    let fd = FastDivisorU32::new(nz);
    let q = n / d_raw;
    let r = n % d_raw;
    assert_eq!(fd.divisor(), nz);
    assert_eq!(fd.is_power_of_two(), d_raw.is_power_of_two());
    assert_eq!(fd.div(n), q);
    assert_eq!(fd.rem(n), r);
    assert_eq!(fd.div_rem(n), (q, r));
    assert_eq!(fd.is_multiple_of(n), r == 0);
}

fuzz_target!(|data: &[u8]| {
    if data.len() < 8 {
        return;
    }
    let d32 = u32::from_le_bytes([data[0], data[1], data[2], data[3]]);
    let n32 = u32::from_le_bytes([data[4], data[5], data[6], data[7]]);
    check_u32(d32, n32);
    if data.len() >= 9 {
        let shift32 = u32::from(data[8] & 31);
        check_u32(d32 >> shift32, n32);
    }
    if data.len() >= 16 {
        let d64 = u64::from_le_bytes([
            data[0], data[1], data[2], data[3], data[4], data[5], data[6], data[7],
        ]);
        let n64 = u64::from_le_bytes([
            data[8], data[9], data[10], data[11], data[12], data[13], data[14], data[15],
        ]);
        check_u64(d64, n64);
        if data.len() >= 17 {
            let shift64 = u32::from(data[16] & 63);
            check_u64(d64 >> shift64, n64);
        }
    }
});
