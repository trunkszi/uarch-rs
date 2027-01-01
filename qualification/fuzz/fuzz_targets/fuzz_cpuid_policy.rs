#![no_main]

use libfuzzer_sys::fuzz_target;
use uarch_detect::quirks::{self, PdepCost};
use uarch_detect::{
    CpuidRegisters, CpuidSource, DetectPolicy, ExecutionDomainPolicy, UnknownPdep, WidePolicy,
    classify, classify_domain,
};
use uarch_tiers::TierId;

#[derive(Clone, Copy)]
struct SynthCpuid {
    basic: CpuidRegisters,
    signature: CpuidRegisters,
    structured: CpuidRegisters,
    extended: CpuidRegisters,
    extended_features: CpuidRegisters,
    power_management: CpuidRegisters,
    xcr0: Option<u64>,
}

impl CpuidSource for SynthCpuid {
    fn cpuid(&self, leaf: u32, subleaf: u32) -> CpuidRegisters {
        if subleaf != 0 {
            return CpuidRegisters::default();
        }
        match leaf {
            0 => self.basic,
            1 => self.signature,
            7 => self.structured,
            0x8000_0000 => self.extended,
            0x8000_0001 => self.extended_features,
            0x8000_0007 => self.power_management,
            _ => CpuidRegisters::default(),
        }
    }

    fn xcr0(&self) -> Option<u64> {
        self.xcr0
    }
}

fn read_u32(slice: &[u8], offset: usize) -> u32 {
    if offset + 4 <= slice.len() {
        u32::from_le_bytes([
            slice[offset],
            slice[offset + 1],
            slice[offset + 2],
            slice[offset + 3],
        ])
    } else {
        0
    }
}

fn decode_cpu(chunk: &[u8]) -> SynthCpuid {
    let flags = chunk.first().copied().unwrap_or(0);
    let vendor: [u8; 12] = match flags & 3 {
        0 => *b"GenuineIntel",
        1 => *b"AuthenticAMD",
        2 => *b"HygonGenuine",
        _ => {
            let mut raw = [b'X'; 12];
            for (i, b) in chunk.iter().skip(1).take(12).enumerate() {
                raw[i] = *b;
            }
            raw
        }
    };
    let basic_eax = if (flags & 4) != 0 {
        7
    } else {
        read_u32(chunk, 1) & 0x1f
    };
    let sig_eax = read_u32(chunk, 5);
    let mut sig_ecx = read_u32(chunk, 9);
    if (flags & 8) != 0 {
        sig_ecx |= (1 << 0)
            | (1 << 9)
            | (1 << 12)
            | (1 << 13)
            | (1 << 19)
            | (1 << 20)
            | (1 << 22)
            | (1 << 23)
            | (1 << 26)
            | (1 << 27)
            | (1 << 28)
            | (1 << 29);
    }
    let mut struct_ebx = read_u32(chunk, 13);
    if (flags & 16) != 0 {
        struct_ebx |= (1 << 3)
            | (1 << 5)
            | (1 << 8)
            | (1 << 16)
            | (1 << 17)
            | (1 << 28)
            | (1 << 30)
            | (1 << 31);
    }
    let ext_eax = if (flags & 32) != 0 {
        0x8000_0007
    } else {
        0x8000_0000 | (read_u32(chunk, 17) & 0x0f)
    };
    let mut ext_ecx = read_u32(chunk, 21);
    if (flags & 8) != 0 {
        ext_ecx |= 1 << 5;
    }
    let xcr0 = match (flags >> 6) & 3 {
        0 => None,
        1 => Some(0x6),
        2 => Some(0xe6),
        _ => Some(u64::from(read_u32(chunk, 25))),
    };
    SynthCpuid {
        basic: CpuidRegisters {
            eax: basic_eax,
            ebx: u32::from_le_bytes([vendor[0], vendor[1], vendor[2], vendor[3]]),
            edx: u32::from_le_bytes([vendor[4], vendor[5], vendor[6], vendor[7]]),
            ecx: u32::from_le_bytes([vendor[8], vendor[9], vendor[10], vendor[11]]),
        },
        signature: CpuidRegisters {
            eax: sig_eax,
            ecx: sig_ecx,
            ..CpuidRegisters::default()
        },
        structured: CpuidRegisters {
            ebx: struct_ebx,
            ..CpuidRegisters::default()
        },
        extended: CpuidRegisters {
            eax: ext_eax,
            ..CpuidRegisters::default()
        },
        extended_features: CpuidRegisters {
            ecx: ext_ecx,
            ..CpuidRegisters::default()
        },
        power_management: CpuidRegisters {
            edx: read_u32(chunk, 29),
            ..CpuidRegisters::default()
        },
        xcr0,
    }
}

const fn tier_rank(tier: TierId) -> u8 {
    match tier {
        TierId::Scalar => 0,
        TierId::Aarch64Neon => 1,
        TierId::X86V3SlowPdep => 2,
        TierId::X86V3 => 3,
        TierId::X86V4 => 4,
    }
}

fuzz_target!(|data: &[u8]| {
    if data.is_empty() {
        return;
    }
    let n_cpus = usize::from(data[0] & 3) + 1;
    let body = &data[1..];
    let mut cpus = Vec::with_capacity(n_cpus);
    for idx in 0..n_cpus {
        let start = idx * 33;
        let chunk = if start < body.len() {
            &body[start..body.len().min(start + 33)]
        } else {
            &[][..]
        };
        cpus.push(decode_cpu(chunk));
    }

    const WIDES: [WidePolicy; 3] = [WidePolicy::Max256, WidePolicy::Auto, WidePolicy::Allow512];
    const PDEPS: [UnknownPdep; 2] = [UnknownPdep::Conservative, UnknownPdep::AssumeFast];
    const DOMAINS: [ExecutionDomainPolicy; 2] = [
        ExecutionDomainPolicy::CommonSubset,
        ExecutionDomainPolicy::RequireHomogeneous,
    ];

    for cpu in &cpus {
        let cost = quirks::pdep_cost(cpu);
        let avoid = quirks::avoid_wide(cpu);
        let prefer = quirks::prefer_wide(cpu);
        if avoid {
            assert!(!prefer);
        }
        for &pdep in &PDEPS {
            let t_max = classify(
                cpu,
                DetectPolicy {
                    wide: WidePolicy::Max256,
                    unknown_pdep: pdep,
                    domain: ExecutionDomainPolicy::CommonSubset,
                },
            );
            let t_auto = classify(
                cpu,
                DetectPolicy {
                    wide: WidePolicy::Auto,
                    unknown_pdep: pdep,
                    domain: ExecutionDomainPolicy::CommonSubset,
                },
            );
            let t_allow = classify(
                cpu,
                DetectPolicy {
                    wide: WidePolicy::Allow512,
                    unknown_pdep: pdep,
                    domain: ExecutionDomainPolicy::CommonSubset,
                },
            );
            assert_ne!(t_max, TierId::X86V4);
            assert!(tier_rank(t_max) <= tier_rank(t_auto));
            assert!(tier_rank(t_auto) <= tier_rank(t_allow));
            if avoid {
                assert_ne!(t_auto, TierId::X86V4);
                assert_ne!(t_allow, TierId::X86V4);
            }
            if cost == PdepCost::Slow
                || (cost == PdepCost::Unknown && pdep == UnknownPdep::Conservative)
            {
                assert!(tier_rank(t_allow) <= tier_rank(TierId::X86V3SlowPdep));
            }
        }
        for &wide in &WIDES {
            let t_cons = classify(
                cpu,
                DetectPolicy {
                    wide,
                    unknown_pdep: UnknownPdep::Conservative,
                    domain: ExecutionDomainPolicy::CommonSubset,
                },
            );
            let t_fast = classify(
                cpu,
                DetectPolicy {
                    wide,
                    unknown_pdep: UnknownPdep::AssumeFast,
                    domain: ExecutionDomainPolicy::CommonSubset,
                },
            );
            assert!(tier_rank(t_cons) <= tier_rank(t_fast));
        }
    }

    let mut reversed = cpus.clone();
    reversed.reverse();
    for &wide in &WIDES {
        for &pdep in &PDEPS {
            let p_common = DetectPolicy {
                wide,
                unknown_pdep: pdep,
                domain: ExecutionDomainPolicy::CommonSubset,
            };
            let p_strict = DetectPolicy {
                wide,
                unknown_pdep: pdep,
                domain: ExecutionDomainPolicy::RequireHomogeneous,
            };
            assert_eq!(classify_domain::<SynthCpuid>(&[], p_common), TierId::Scalar);
            assert_eq!(classify_domain::<SynthCpuid>(&[], p_strict), TierId::Scalar);
            assert_eq!(
                classify_domain(&cpus[..1], p_common),
                classify(&cpus[0], p_common)
            );
            assert_eq!(
                classify_domain(&cpus[..1], p_strict),
                classify(&cpus[0], p_strict)
            );

            let dom_common = classify_domain(&cpus, p_common);
            let dom_strict = classify_domain(&cpus, p_strict);
            assert!(tier_rank(dom_strict) <= tier_rank(dom_common));
            assert_eq!(dom_common, classify_domain(&reversed, p_common));
            assert_eq!(dom_strict, classify_domain(&reversed, p_strict));
            if cpus.iter().any(|c| classify(c, p_common) == TierId::Scalar) {
                assert_eq!(dom_common, TierId::Scalar);
                assert_eq!(dom_strict, TierId::Scalar);
            }
            for &domain in &DOMAINS {
                let d_tier = classify_domain(
                    &cpus,
                    DetectPolicy {
                        wide,
                        unknown_pdep: pdep,
                        domain,
                    },
                );
                if wide == WidePolicy::Max256 {
                    assert_ne!(d_tier, TierId::X86V4);
                }
            }
        }
    }
});
