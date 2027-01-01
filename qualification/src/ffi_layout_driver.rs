#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

use core::mem::{align_of, offset_of, size_of};
use core::num::NonZeroU64;
use serde::Serialize;
use uarch_core::arithmetic::FastDivisorU64;
use uarch_core::layout::{CacheAligned, Isolated};

uarch_core::bitword! {
    struct BitWordU64(u64) {
        [0] READY,
        [8..=15] KIND: u8,
        [32..=63] SEQ: u32,
    }
}

const _: () = {
    assert!(size_of::<FastDivisorU64>() == size_of::<[u64; 3]>());
    assert!(align_of::<FastDivisorU64>() == align_of::<[u64; 3]>());
    assert!(size_of::<BitWordU64>() == size_of::<u64>());
    assert!(align_of::<BitWordU64>() == align_of::<u64>());
};

const DIVISOR_SAMPLES: [u64; 10] = [1, 2, 3, 5, 7, 10, 64, 97, 1000, u64::MAX];

#[derive(Serialize)]
struct TypeLayout {
    size: usize,
    align: usize,
    value_offset: usize,
}

#[derive(Serialize)]
struct DivisorSample {
    divisor: u64,
    words: [u64; 3],
    is_power_of_two: bool,
}

#[derive(Serialize)]
struct Layouts {
    #[serde(rename = "CacheAlignedU64")]
    cache_aligned_u64: TypeLayout,
    #[serde(rename = "IsolatedU64")]
    isolated_u64: TypeLayout,
    #[serde(rename = "FastDivisorU64")]
    fast_divisor_u64: TypeLayout,
    #[serde(rename = "BitWordU64")]
    bit_word_u64: TypeLayout,
}

#[derive(Serialize)]
struct Report {
    layouts: Layouts,
    divisor_samples: Vec<DivisorSample>,
    bitword_probe_raw: u64,
}

fn fast_divisor_words(divisor: FastDivisorU64) -> [u64; 3] {
    // SAFETY: FastDivisorU64 is #[repr(C)] over (NonZeroU64, u64, u64) with
    // verified NoPadding and identical size/alignment to [u64; 3].
    unsafe { core::mem::transmute::<FastDivisorU64, [u64; 3]>(divisor) }
}

fn main() {
    let mut divisor_samples = Vec::with_capacity(DIVISOR_SAMPLES.len());
    for raw in DIVISOR_SAMPLES {
        let Some(nz) = NonZeroU64::new(raw) else {
            eprintln!("unexpected zero divisor sample");
            std::process::exit(1);
        };
        let fast = FastDivisorU64::new(nz);
        divisor_samples.push(DivisorSample {
            divisor: raw,
            words: fast_divisor_words(fast),
            is_power_of_two: fast.is_power_of_two(),
        });
    }

    let mut word = BitWordU64::new(0).patch(BitWordU64::KIND.patch(0xAB));
    word |= BitWordU64::READY;
    let word = word
        .wrapping_add_top_field(BitWordU64::SEQ, 0xFFFF_FFFF)
        .wrapping_add_top_field(BitWordU64::SEQ, 2);

    let report = Report {
        layouts: Layouts {
            cache_aligned_u64: TypeLayout {
                size: size_of::<CacheAligned<u64>>(),
                align: align_of::<CacheAligned<u64>>(),
                value_offset: offset_of!(CacheAligned<u64>, value),
            },
            isolated_u64: TypeLayout {
                size: size_of::<Isolated<u64>>(),
                align: align_of::<Isolated<u64>>(),
                value_offset: offset_of!(Isolated<u64>, value),
            },
            fast_divisor_u64: TypeLayout {
                size: size_of::<FastDivisorU64>(),
                align: align_of::<FastDivisorU64>(),
                value_offset: 0,
            },
            bit_word_u64: TypeLayout {
                size: size_of::<BitWordU64>(),
                align: align_of::<BitWordU64>(),
                value_offset: 0,
            },
        },
        divisor_samples,
        bitword_probe_raw: word.raw(),
    };

    match sonic_rs::to_string_pretty(&report) {
        Ok(json) => println!("{json}"),
        Err(err) => {
            eprintln!("failed to serialize ffi layout report: {err}");
            std::process::exit(1);
        }
    }
}
