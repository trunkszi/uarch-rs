#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

use core::num::{NonZeroU32, NonZeroU64};
use serde::Serialize;
use std::process::ExitCode;
use uarch_arch::{Arch, Scalar, Tier, X86V3, X86V3SlowPdep, X86V4};
use uarch_core::arithmetic::{FastDivisorU32, FastDivisorU64, PowerOfTwo};
use uarch_core::bits::{BitPatch, BitPattern, Bitmap64};
use uarch_core::flow::predicate;
use uarch_core::{bitword, ilp_all, ilp_any};
use uarch_detect::{DetectPolicy, ExecutionDomainPolicy, UnknownPdep, WidePolicy, detect};

bitword! {
    struct OracleWord(u64) {
        [0] READY,
        [1] ACTIVE,
        [7] LOCKED,
        [8..=15] MODE: u8,
        [16..=31] TAG: u16,
        [32..=63] COUNT: u32,
    }
}

struct SplitMix64 {
    state: u64,
}

impl SplitMix64 {
    const fn new(seed: u64) -> Self {
        Self { state: seed }
    }

    #[inline(always)]
    fn next_u64(&mut self) -> u64 {
        self.state = self.state.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }
}

#[derive(Serialize)]
struct OracleReport {
    random_inputs: u64,
    x86_tiers: u32,
    mismatches: u64,
    edge_inputs: u64,
    seed: u64,
    inject_bit_flip: bool,
    error: Option<String>,
}

struct Config {
    inputs: u64,
    seed: u64,
    inject_bit_flip: bool,
}

fn parse_u64_arg(raw: &str) -> Result<u64, String> {
    if let Some(hex) = raw.strip_prefix("0x").or_else(|| raw.strip_prefix("0X")) {
        u64::from_str_radix(hex, 16).map_err(|err| format!("invalid hex integer {raw:?}: {err}"))
    } else {
        raw.parse::<u64>()
            .map_err(|err| format!("invalid integer {raw:?}: {err}"))
    }
}

fn parse_args() -> Result<Config, String> {
    let mut inputs = 1_000_000u64;
    let mut seed = 0x9e37_79b9_7f4a_7c15u64;
    let mut inject_bit_flip = false;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--inputs" => {
                let raw = args
                    .next()
                    .ok_or_else(|| "--inputs requires a value".to_owned())?;
                inputs = parse_u64_arg(&raw)?;
            }
            "--seed" => {
                let raw = args
                    .next()
                    .ok_or_else(|| "--seed requires a value".to_owned())?;
                seed = parse_u64_arg(&raw)?;
            }
            "--inject-bit-flip" => {
                inject_bit_flip = true;
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(Config {
        inputs,
        seed,
        inject_bit_flip,
    })
}

fn ref_bit_gather(val: u64, mask: u64) -> u64 {
    let mut out = 0u64;
    let mut dst = 0u32;
    let mut bit = 0u32;
    while bit < 64 {
        if ((mask >> bit) & 1) != 0 {
            if ((val >> bit) & 1) != 0 {
                out |= 1u64 << dst;
            }
            dst += 1;
        }
        bit += 1;
    }
    out
}

fn ref_bit_scatter(val: u64, mask: u64) -> u64 {
    let mut out = 0u64;
    let mut src = 0u32;
    let mut bit = 0u32;
    while bit < 64 {
        if ((mask >> bit) & 1) != 0 {
            if ((val >> src) & 1) != 0 {
                out |= 1u64 << bit;
            }
            src += 1;
        }
        bit += 1;
    }
    out
}

fn ref_masked_sum_lt_i64x4(keys: &[i64; 4], vals: &[i64; 4], limit: i64) -> i64 {
    let mut acc = 0i64;
    let mut i = 0usize;
    while i < 4 {
        if keys[i] < limit {
            acc = acc.wrapping_add(vals[i]);
        }
        i += 1;
    }
    acc
}

fn ref_find_first_ge_i64x4(keys: &[i64; 4], target: i64) -> Option<u32> {
    let mut i = 0usize;
    while i < 4 {
        if keys[i] >= target {
            return Some(i as u32);
        }
        i += 1;
    }
    None
}

#[inline(always)]
fn check_arithmetic(d64: u64, n64: u64, d32: u32, n32: u32, mismatches: &mut u64) {
    if let Some(nz64) = NonZeroU64::new(d64) {
        let fd = FastDivisorU64::new(nz64);
        let q_ref = n64 / d64;
        let r_ref = n64 % d64;
        *mismatches += u64::from(fd.divisor() != nz64);
        *mismatches += u64::from(fd.is_power_of_two() != d64.is_power_of_two());
        *mismatches += u64::from(fd.div(n64) != q_ref);
        *mismatches += u64::from(fd.rem(n64) != r_ref);
        *mismatches += u64::from(fd.div_rem(n64) != (q_ref, r_ref));
        *mismatches += u64::from(fd.div_branchless(n64) != q_ref);
        *mismatches += u64::from(fd.rem_branchless(n64) != r_ref);
        *mismatches += u64::from(fd.div_rem_branchless(n64) != (q_ref, r_ref));
        *mismatches += u64::from(fd.is_multiple_of(n64) != (r_ref == 0));
    }
    if let Some(nz32) = NonZeroU32::new(d32) {
        let fd = FastDivisorU32::new(nz32);
        let q_ref = n32 / d32;
        let r_ref = n32 % d32;
        *mismatches += u64::from(fd.divisor() != nz32);
        *mismatches += u64::from(fd.is_power_of_two() != d32.is_power_of_two());
        *mismatches += u64::from(fd.div(n32) != q_ref);
        *mismatches += u64::from(fd.rem(n32) != r_ref);
        *mismatches += u64::from(fd.div_rem(n32) != (q_ref, r_ref));
        *mismatches += u64::from(fd.is_multiple_of(n32) != (r_ref == 0));
    }
    let p_div = n64 / 64;
    let p_rem = n64 % 64;
    let p_down = p_div * 64;
    let p_off = if p_rem == 0 { 0 } else { 64 - p_rem };
    let p_up = n64.checked_add(63).map(|sum| (sum / 64) * 64);
    *mismatches += u64::from(PowerOfTwo::<6>::div_u64(n64) != p_div);
    *mismatches += u64::from(PowerOfTwo::<6>::rem_u64(n64) != p_rem);
    *mismatches += u64::from(PowerOfTwo::<6>::wrap_u64(n64) != p_rem);
    *mismatches += u64::from(PowerOfTwo::<6>::div_rem_u64(n64) != (p_div, p_rem));
    *mismatches += u64::from(PowerOfTwo::<6>::is_multiple_of_u64(n64) != (p_rem == 0));
    *mismatches += u64::from(PowerOfTwo::<6>::align_down_u64(n64) != p_down);
    *mismatches += u64::from(PowerOfTwo::<6>::alignment_offset_u64(n64) != p_off);
    *mismatches += u64::from(PowerOfTwo::<6>::checked_align_up_u64(n64) != p_up);
}

#[inline(always)]
fn check_bits_and_flow(raw: u64, aux: u64, pop_bitmap: bool, mismatches: &mut u64) {
    let word = OracleWord::new(raw);
    let mode = (aux & 0xff) as u8;
    let tag = ((aux >> 8) & 0xffff) as u16;
    let delta = (aux >> 32) as u32;
    let flag_ready = (aux & (1 << 24)) != 0;

    *mismatches += u64::from(word.test(OracleWord::READY) != ((raw & 1) != 0));
    *mismatches += u64::from(word.test(OracleWord::ACTIVE) != ((raw & 2) != 0));
    *mismatches += u64::from(word.test(OracleWord::LOCKED) != ((raw & (1 << 7)) != 0));
    *mismatches += u64::from(word.get(OracleWord::MODE) != ((raw >> 8) & 0xff) as u8);
    *mismatches += u64::from(word.get(OracleWord::TAG) != ((raw >> 16) & 0xffff) as u16);
    *mismatches += u64::from(word.get(OracleWord::COUNT) != (raw >> 32) as u32);

    let patch = BitPatch::EMPTY
        .with_flag(OracleWord::READY, flag_ready)
        .with_field(OracleWord::MODE, u64::from(mode))
        .then(OracleWord::TAG.patch(tag));
    let patched = word.patch(patch);
    let expected_patched = (raw & !(1u64 | (0xffu64 << 8) | (0xffffu64 << 16)))
        | u64::from(flag_ready)
        | (u64::from(mode) << 8)
        | (u64::from(tag) << 16);
    *mismatches += u64::from(patched.raw() != expected_patched);

    let pat = BitPattern::ANY
        .and_flag(OracleWord::READY)
        .and_not(OracleWord::ACTIVE)
        .and_eq(OracleWord::MODE, u64::from(mode));
    let expected_match = (raw & 1) != 0 && (raw & 2) == 0 && ((raw >> 8) & 0xff) == u64::from(mode);
    *mismatches += u64::from(word.matches(pat) != expected_match);

    let top_added = word.wrapping_add_top_field(OracleWord::COUNT, u64::from(delta));
    let top_hi = ((raw >> 32) as u32).wrapping_add(delta);
    let expected_top = (raw & 0xffff_ffff) | (u64::from(top_hi) << 32);
    *mismatches += u64::from(top_added.raw() != expected_top);

    let mid_added = word.wrapping_add_field(OracleWord::MODE, u64::from(delta & 0xff));
    let mid_val = ((raw >> 8) as u8).wrapping_add(delta as u8);
    let expected_mid = (raw & !(0xffu64 << 8)) | (u64::from(mid_val) << 8);
    *mismatches += u64::from(mid_added.raw() != expected_mid);

    let bm = Bitmap64::new(raw);
    let bit_idx = (aux & 63) as u32;
    *mismatches += u64::from(bm.count_ones() != raw.count_ones());
    *mismatches += u64::from(bm.is_empty() != (raw == 0));
    *mismatches += u64::from(bm.test(bit_idx) != (((raw >> bit_idx) & 1) != 0));
    let ref_lo = if raw == 0 {
        None
    } else {
        Some(raw.trailing_zeros())
    };
    let ref_hi = if raw == 0 {
        None
    } else {
        Some(63 - raw.leading_zeros())
    };
    *mismatches += u64::from(bm.lowest_one_index() != ref_lo);
    *mismatches += u64::from(bm.highest_one_index() != ref_hi);
    if pop_bitmap {
        let mut copy = bm;
        let mut rebuilt = 0u64;
        let mut count = 0u32;
        let mut prev: Option<u32> = None;
        while let Some(idx) = copy.pop_lowest_one() {
            if let Some(p) = prev {
                *mismatches += u64::from(idx <= p);
            }
            prev = Some(idx);
            rebuilt |= 1u64 << idx;
            count += 1;
        }
        *mismatches += u64::from(rebuilt != raw || count != raw.count_ones() || !copy.is_empty());
    }

    let c0 = (aux & 1) != 0;
    let c1 = (aux & 2) != 0;
    let c2 = (aux & 4) != 0;
    let c3 = (aux & 8) != 0;
    let p = predicate(c0);
    let ref_u64 = if c0 { raw } else { aux };
    let ref_i64 = if c0 { raw as i64 } else { aux as i64 };
    let ref_u32 = if c0 { raw as u32 } else { aux as u32 };
    let ref_sign = if c0 {
        raw as i64
    } else {
        (raw as i64).wrapping_neg()
    };
    let ref_mul = if c0 { raw } else { 0 };
    *mismatches += u64::from(p.select_register(raw, aux) != ref_u64);
    *mismatches += u64::from(p.select_register(raw as i64, aux as i64) != ref_i64);
    *mismatches += u64::from(p.select_register(raw as u32, aux as u32) != ref_u32);
    *mismatches += u64::from(p.select(raw, aux) != ref_u64);
    *mismatches += u64::from(p.select_sign_i64(raw as i64) != ref_sign);
    *mismatches += u64::from((p * raw) != ref_mul);
    *mismatches += u64::from(ilp_all!(c0, c1, c2, c3) != (c0 && c1 && c2 && c3));
    *mismatches += u64::from(ilp_any!(c0, c1, c2, c3) != (c0 || c1 || c2 || c3));
}

#[derive(Clone, Copy)]
struct X86Tiers {
    scalar: Scalar,
    v3: X86V3,
    v3_slow: X86V3SlowPdep,
    v4: X86V4,
}

struct ArchSample<'a> {
    val: u64,
    mask: u64,
    keys: &'a [i64; 4],
    vals: &'a [i64; 4],
    limit: i64,
    inject_flip: bool,
}

#[inline(always)]
fn check_arch_tiers(tiers: X86Tiers, sample: &ArchSample<'_>, mismatches: &mut u64) {
    let val = sample.val;
    let mask = sample.mask;
    let keys = sample.keys;
    let vals = sample.vals;
    let limit = sample.limit;

    let g_ref = ref_bit_gather(val, mask);
    let s_ref = ref_bit_scatter(val, mask);
    let sum_ref = ref_masked_sum_lt_i64x4(keys, vals, limit);
    let ge_ref = ref_find_first_ge_i64x4(keys, limit);

    let g_s = tiers.scalar.bit_gather(val, mask);
    let g_v3 = tiers.v3.bit_gather(val, mask);
    let g_sl = tiers.v3_slow.bit_gather(val, mask);
    let mut g_v4 = tiers.v4.bit_gather(val, mask);
    if sample.inject_flip {
        g_v4 ^= 1;
    }

    let s_s = tiers.scalar.bit_scatter(val, mask);
    let s_v3 = tiers.v3.bit_scatter(val, mask);
    let s_sl = tiers.v3_slow.bit_scatter(val, mask);
    let s_v4 = tiers.v4.bit_scatter(val, mask);

    let m_s = tiers.scalar.masked_sum_lt_i64x4(keys, vals, limit);
    let m_v3 = tiers.v3.masked_sum_lt_i64x4(keys, vals, limit);
    let m_sl = tiers.v3_slow.masked_sum_lt_i64x4(keys, vals, limit);
    let m_v4 = tiers.v4.masked_sum_lt_i64x4(keys, vals, limit);

    let f_s = tiers.scalar.find_first_ge_i64x4(keys, limit);
    let f_v3 = tiers.v3.find_first_ge_i64x4(keys, limit);
    let f_sl = tiers.v3_slow.find_first_ge_i64x4(keys, limit);
    let f_v4 = tiers.v4.find_first_ge_i64x4(keys, limit);

    *mismatches += u64::from(g_s != g_ref)
        + u64::from(g_v3 != g_ref)
        + u64::from(g_sl != g_ref)
        + u64::from(g_v4 != g_ref);
    *mismatches += u64::from(s_s != s_ref)
        + u64::from(s_v3 != s_ref)
        + u64::from(s_sl != s_ref)
        + u64::from(s_v4 != s_ref);
    *mismatches += u64::from(m_s != sum_ref)
        + u64::from(m_v3 != sum_ref)
        + u64::from(m_sl != sum_ref)
        + u64::from(m_v4 != sum_ref);
    *mismatches += u64::from(f_s != ge_ref)
        + u64::from(f_v3 != ge_ref)
        + u64::from(f_sl != ge_ref)
        + u64::from(f_v4 != ge_ref);
}

fn acquire_x86_tiers() -> Result<X86Tiers, String> {
    let policy = DetectPolicy {
        wide: WidePolicy::Allow512,
        unknown_pdep: UnknownPdep::AssumeFast,
        domain: ExecutionDomainPolicy::CommonSubset,
    };
    match detect(policy) {
        Ok(Tier::X86V4(v4)) => {
            // SAFETY: Real `detect(policy)` returned `Tier::X86V4`, proving every
            // execution CPU in the audited domain supports x86-64-v4 and XCR0
            // SSE/AVX/opmask/ZMM state, which is a strict superset of x86-64-v3.
            let (v3, v3_slow) = unsafe { (X86V3::new_unchecked(), X86V3SlowPdep::new_unchecked()) };
            Ok(X86Tiers {
                scalar: Scalar::new(),
                v3,
                v3_slow,
                v4,
            })
        }
        Ok(other) => Err(format!(
            "host must support X86V4 to verify all 4 x86 tiers, detected {:?}",
            other.id()
        )),
        Err(err) => Err(format!("runtime detect failed: {err}")),
    }
}

fn print_report(report: &OracleReport) {
    match sonic_rs::to_string(report) {
        Ok(text) => println!("{text}"),
        Err(err) => eprintln!("failed to serialize oracle report: {err}"),
    }
}

fn main() -> ExitCode {
    let cfg = match parse_args() {
        Ok(cfg) => cfg,
        Err(msg) => {
            eprintln!("oracle_driver argument error: {msg}");
            return ExitCode::from(2);
        }
    };
    let tiers = match acquire_x86_tiers() {
        Ok(tiers) => tiers,
        Err(msg) => {
            let report = OracleReport {
                random_inputs: 0,
                x86_tiers: 0,
                mismatches: 1,
                edge_inputs: 0,
                seed: cfg.seed,
                inject_bit_flip: cfg.inject_bit_flip,
                error: Some(msg),
            };
            print_report(&report);
            return ExitCode::FAILURE;
        }
    };

    const EDGES: [u64; 18] = [
        0,
        1,
        2,
        3,
        4,
        7,
        8,
        15,
        31,
        63,
        64,
        65,
        (1u64 << 31) - 1,
        1u64 << 31,
        u32::MAX as u64,
        (u32::MAX as u64) + 1,
        1u64 << 63,
        u64::MAX,
    ];

    let mut mismatches = 0u64;
    let mut edge_inputs = 0u64;
    for &d in &EDGES {
        for &n in &EDGES {
            let d64 = if d == 0 { 1 } else { d };
            let d32 = if (d as u32) == 0 { 1 } else { d as u32 };
            check_arithmetic(d64, n, d32, n as u32, &mut mismatches);
            check_bits_and_flow(n, d, true, &mut mismatches);
            let keys = [n as i64, d as i64, i64::MIN, i64::MAX];
            let vals = [i64::MAX, 1, -1, n as i64];
            let sample = ArchSample {
                val: n,
                mask: d,
                keys: &keys,
                vals: &vals,
                limit: d as i64,
                inject_flip: false,
            };
            check_arch_tiers(tiers, &sample, &mut mismatches);
            edge_inputs += 1;
        }
    }

    let mut rng = SplitMix64::new(cfg.seed);
    let mut i = 0u64;
    while i < cfg.inputs {
        let a = rng.next_u64();
        let b = rng.next_u64();
        let c = rng.next_u64();
        let shift64 = (c & 63) as u32;
        let d64_raw = a >> shift64;
        let d64 = if d64_raw == 0 { 1 } else { d64_raw };
        let shift32 = ((c >> 6) & 31) as u32;
        let d32_raw = (a as u32) >> shift32;
        let d32 = if d32_raw == 0 { 1 } else { d32_raw };
        check_arithmetic(d64, b, d32, b as u32, &mut mismatches);
        check_bits_and_flow(a, b, (i & 7) == 0, &mut mismatches);
        let keys = [
            a as i64,
            b as i64,
            c as i64,
            a.wrapping_add(b).wrapping_sub(c) as i64,
        ];
        let vals = [
            c.rotate_left(17) as i64,
            a.rotate_right(11) as i64,
            b.wrapping_mul(3) as i64,
            (a ^ b ^ c) as i64,
        ];
        let sample = ArchSample {
            val: a,
            mask: b,
            keys: &keys,
            vals: &vals,
            limit: c as i64,
            inject_flip: cfg.inject_bit_flip && i == 0,
        };
        check_arch_tiers(tiers, &sample, &mut mismatches);
        i += 1;
    }

    let report = OracleReport {
        random_inputs: cfg.inputs,
        x86_tiers: 4,
        mismatches,
        edge_inputs,
        seed: cfg.seed,
        inject_bit_flip: cfg.inject_bit_flip,
        error: None,
    };
    print_report(&report);
    if mismatches == 0 {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
