#![no_std]

//! External consumer macro hygiene check with no prelude import and local shadowing.

pub mod shadowed {
    // Local items shadowing standard and internal names.
    pub struct Result;
    pub struct Option;
    pub struct Copy;
    pub struct Clone;
    pub mod uarch_core {}
    pub mod uarch_arch {}
    pub mod core {}

    pub const SHADOWED_ITEMS: usize = 7;

    uarch::bitword! {
        pub struct Meta(u64) {
            [0] pub READY,
            [1] pub BUSY,
            [8..=15] pub KIND: u8,
            [32..=63] pub SEQ: u32,
        }
    }

    pub const META_PATTERN: uarch::bits::BitPattern<Meta> =
        uarch::pattern!(Meta { READY & !BUSY & KIND == 0x2A });

    pub const META_PATCH: uarch::bits::BitPatch<Meta> = uarch::patch!(Meta {
        READY: true,
        BUSY: false,
        KIND: 0x2A,
    });

    #[uarch::cache_line]
    pub struct HotLine {
        pub key: u64,
        pub payload: [u8; 56],
    }

    #[uarch::isolated(full)]
    pub struct CrossCoreCursor {
        pub head: u64,
        pub tail: u64,
        pub pad: [u64; 14],
    }

    #[uarch::register_pass]
    #[derive(::core::marker::Copy, ::core::clone::Clone)]
    pub struct RegPair {
        pub lo: u64,
        pub hi: u64,
    }

    #[uarch::hot_inline]
    pub fn hot_mix(pair: RegPair) -> u64 {
        pair.lo.wrapping_add(pair.hi)
    }

    #[uarch::cold_sink]
    pub fn cold_fallback(code: u64) -> u64 {
        code.wrapping_mul(3)
    }

    #[uarch::multiversion]
    pub fn gather_word<A: uarch::Arch>(arch: A, value: u64, mask: u64) -> u64 {
        <A as uarch::Arch>::bit_gather(arch, value, mask)
    }

    pub fn touch_shadowed() -> (Result, Option, Copy, Clone) {
        (Result, Option, Copy, Clone)
    }
}

#[cfg(test)]
mod tests {
    use crate::shadowed::{
        CrossCoreCursor, HotLine, META_PATCH, META_PATTERN, Meta, RegPair, SHADOWED_ITEMS,
        cold_fallback, gather_word, hot_mix, touch_shadowed,
    };

    #[test]
    fn all_nine_macros_work_under_shadowing() {
        let _ = touch_shadowed();
        assert_eq!(SHADOWED_ITEMS, 7);

        let word = Meta::new(0x0000_0001_0000_0002)
            .patch(META_PATCH)
            .wrapping_add_top_field(Meta::SEQ, 4);
        assert!(word.matches(META_PATTERN));
        assert_eq!(word.get(Meta::KIND), 0x2A);
        assert_eq!(word.get(Meta::SEQ), 5);

        let line = HotLine {
            key: 99,
            payload: [1; 56],
        };
        assert_eq!(::core::mem::size_of::<HotLine>(), 64);
        assert_eq!(::core::mem::align_of::<HotLine>(), 64);
        assert_eq!(line.key, 99);

        let cursor = CrossCoreCursor {
            head: 1,
            tail: 2,
            pad: [0; 14],
        };
        assert_eq!(::core::mem::size_of::<CrossCoreCursor>(), 128);
        assert_eq!(::core::mem::align_of::<CrossCoreCursor>(), 128);
        assert_eq!(cursor.head + cursor.tail, 3);

        let pair = RegPair { lo: 10, hi: 20 };
        assert_eq!(::core::mem::size_of::<RegPair>(), 16);
        assert_eq!(hot_mix(pair), 30);
        assert_eq!(cold_fallback(7), 21);

        let gathered = gather_word(uarch::Scalar::new(), 0xF0F0, 0x0FF0);
        assert_eq!(gathered, 0x000F);
    }
}
