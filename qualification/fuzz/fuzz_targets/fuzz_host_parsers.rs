#![no_main]

use libfuzzer_sys::fuzz_target;
use uarch_detect::host::parse_proc_cpuinfo;
use uarch_detect::{
    CpuidRegisters, CpuidSource, DetectPolicy, ExecutionDomainPolicy, UnknownPdep, WidePolicy,
    classify, classify_domain,
};

#[derive(Clone, Copy)]
struct FixedLocal {
    vendor: [u8; 12],
    sig_eax: u32,
    sig_ecx: u32,
    struct_ebx: u32,
    ext_ecx: u32,
    xcr0: Option<u64>,
}

impl CpuidSource for FixedLocal {
    fn cpuid(&self, leaf: u32, subleaf: u32) -> CpuidRegisters {
        if subleaf != 0 {
            return CpuidRegisters::default();
        }
        match leaf {
            0 => CpuidRegisters {
                eax: 7,
                ebx: u32::from_le_bytes([
                    self.vendor[0],
                    self.vendor[1],
                    self.vendor[2],
                    self.vendor[3],
                ]),
                edx: u32::from_le_bytes([
                    self.vendor[4],
                    self.vendor[5],
                    self.vendor[6],
                    self.vendor[7],
                ]),
                ecx: u32::from_le_bytes([
                    self.vendor[8],
                    self.vendor[9],
                    self.vendor[10],
                    self.vendor[11],
                ]),
            },
            1 => CpuidRegisters {
                eax: self.sig_eax,
                ecx: self.sig_ecx,
                ..CpuidRegisters::default()
            },
            7 => CpuidRegisters {
                ebx: self.struct_ebx,
                ..CpuidRegisters::default()
            },
            0x8000_0000 => CpuidRegisters {
                eax: 0x8000_0007,
                ..CpuidRegisters::default()
            },
            0x8000_0001 => CpuidRegisters {
                ecx: self.ext_ecx,
                ..CpuidRegisters::default()
            },
            0x8000_0007 => CpuidRegisters {
                edx: 1 << 8,
                ..CpuidRegisters::default()
            },
            _ => CpuidRegisters::default(),
        }
    }

    fn xcr0(&self) -> Option<u64> {
        self.xcr0
    }
}

fn build_local(selector: u8) -> FixedLocal {
    let base_ecx = (1 << 0)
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
    let base_ebx =
        (1 << 3) | (1 << 5) | (1 << 8) | (1 << 16) | (1 << 17) | (1 << 28) | (1 << 30) | (1 << 31);
    let hypervisor = if (selector & 0x10) != 0 { 1 << 31 } else { 0 };
    let prefetchw = if (selector & 0x20) != 0 { 1 << 8 } else { 0 };
    if (selector & 0x08) != 0 {
        FixedLocal {
            vendor: *b"AuthenticAMD",
            sig_eax: 0x00b7_0f00,
            sig_ecx: base_ecx | hypervisor,
            struct_ebx: base_ebx,
            ext_ecx: (1 << 5) | prefetchw,
            xcr0: Some(0xe6),
        }
    } else {
        FixedLocal {
            vendor: *b"GenuineIntel",
            sig_eax: 0x0009_06e0,
            sig_ecx: base_ecx | hypervisor,
            struct_ebx: base_ebx,
            ext_ecx: (1 << 5) | prefetchw,
            xcr0: Some(0xe6),
        }
    }
}

fn check_parse(text: &str, cpus: &[u32], local: &FixedLocal) {
    let first = parse_proc_cpuinfo(text, cpus, local);
    let second = parse_proc_cpuinfo(text, cpus, local);
    assert_eq!(first, second);
    if cpus.is_empty() {
        assert!(first.is_none());
        return;
    }
    let mut has_dup = false;
    for i in 0..cpus.len() {
        for j in (i + 1)..cpus.len() {
            if cpus[i] == cpus[j] {
                has_dup = true;
            }
        }
    }
    if has_dup {
        assert!(first.is_none());
        return;
    }
    if let Some(snaps) = first {
        assert_eq!(snaps.len(), cpus.len());
        let policies = [
            DetectPolicy::default(),
            DetectPolicy {
                wide: WidePolicy::Auto,
                unknown_pdep: UnknownPdep::Conservative,
                domain: ExecutionDomainPolicy::RequireHomogeneous,
            },
            DetectPolicy {
                wide: WidePolicy::Allow512,
                unknown_pdep: UnknownPdep::AssumeFast,
                domain: ExecutionDomainPolicy::CommonSubset,
            },
        ];
        for policy in policies {
            for snap in &snaps {
                let _ = classify(snap, policy);
            }
            let _ = classify_domain(&snaps, policy);
        }
    }
}

fuzz_target!(|data: &[u8]| {
    if data.is_empty() {
        let local = build_local(0);
        assert!(parse_proc_cpuinfo("", &[], &local).is_none());
        assert!(parse_proc_cpuinfo("", &[0], &local).is_none());
        return;
    }
    let header = data[0];
    let local = build_local(header);
    let rest = &data[1..];
    let cpu_count = usize::from(header & 0x07).min(4);
    let (cpu_bytes, body) = if rest.len() >= cpu_count {
        rest.split_at(cpu_count)
    } else {
        (rest, &[][..])
    };
    let cpus: Vec<u32> = if header == 0xff {
        Vec::new()
    } else if cpu_bytes.is_empty() {
        vec![0]
    } else {
        cpu_bytes.iter().map(|&b| u32::from(b & 0x0f)).collect()
    };

    if let Ok(text) = core::str::from_utf8(body) {
        check_parse(text, &cpus, &local);
    } else {
        let lossy = String::from_utf8_lossy(body);
        check_parse(&lossy, &cpus, &local);
    }
});
