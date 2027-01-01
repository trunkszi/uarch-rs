#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

use serde::Serialize;
use std::collections::BTreeMap;
use std::process::ExitCode;
use uarch_detect::host::parse_proc_cpuinfo;
use uarch_detect::quirks::{self, PdepCost};
use uarch_detect::{
    CpuidRegisters, CpuidSource, DetectPolicy, DomainEvidence, ExecutionDomainPolicy,
    HostHardwareAudit, Observed, UnknownPdep, WidePolicy, classify, classify_domain,
    detect_with_evidence, hwcap,
};
use uarch_tiers::TierId;

#[derive(Clone, Default)]
struct FakeCpuid {
    entries: BTreeMap<(u32, u32), CpuidRegisters>,
    xcr0: Option<u64>,
}

impl CpuidSource for FakeCpuid {
    fn cpuid(&self, leaf: u32, subleaf: u32) -> CpuidRegisters {
        self.entries
            .get(&(leaf, subleaf))
            .copied()
            .unwrap_or_default()
    }

    fn xcr0(&self) -> Option<u64> {
        self.xcr0
    }
}

fn encode_family_model(family: u16, model: u16) -> u32 {
    let base_family = family.min(15);
    let ext_family = family.saturating_sub(15);
    let base_model = model & 0x0f;
    let ext_model = (model >> 4) & 0x0f;
    (u32::from(base_family) << 8)
        | (u32::from(ext_family) << 20)
        | (u32::from(base_model) << 4)
        | (u32::from(ext_model) << 16)
}

fn make_v4(vendor: &[u8; 12], family: u16, model: u16, hypervisor: bool) -> FakeCpuid {
    let mut src = FakeCpuid {
        entries: BTreeMap::new(),
        xcr0: Some(0xe6),
    };
    src.entries.insert(
        (0, 0),
        CpuidRegisters {
            eax: 7,
            ebx: u32::from_le_bytes([vendor[0], vendor[1], vendor[2], vendor[3]]),
            edx: u32::from_le_bytes([vendor[4], vendor[5], vendor[6], vendor[7]]),
            ecx: u32::from_le_bytes([vendor[8], vendor[9], vendor[10], vendor[11]]),
        },
    );
    let mut ecx1 = (1 << 0)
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
    if hypervisor {
        ecx1 |= 1 << 31;
    }
    src.entries.insert(
        (1, 0),
        CpuidRegisters {
            eax: encode_family_model(family, model),
            ecx: ecx1,
            ..CpuidRegisters::default()
        },
    );
    src.entries.insert(
        (7, 0),
        CpuidRegisters {
            ebx: (1 << 3)
                | (1 << 5)
                | (1 << 8)
                | (1 << 16)
                | (1 << 17)
                | (1 << 28)
                | (1 << 30)
                | (1 << 31),
            ..CpuidRegisters::default()
        },
    );
    src.entries.insert(
        (0x8000_0000, 0),
        CpuidRegisters {
            eax: 0x8000_0007,
            ..CpuidRegisters::default()
        },
    );
    src.entries.insert(
        (0x8000_0001, 0),
        CpuidRegisters {
            ecx: (1 << 5) | (1 << 8),
            ..CpuidRegisters::default()
        },
    );
    src.entries.insert(
        (0x8000_0007, 0),
        CpuidRegisters {
            edx: 1 << 8,
            ..CpuidRegisters::default()
        },
    );
    src
}

const VALID_RECORD: &str = "processor : 2
vendor_id : GenuineIntel
cpu family : 6
model : 158
cpuid level : 7
flags : pni ssse3 fma cx16 sse4_1 sse4_2 movbe popcnt xsave avx f16c bmi1 avx2 bmi2 abm avx512f avx512dq avx512cd avx512bw avx512vl 3dnowprefetch nonstop_tsc";

#[derive(Serialize)]
struct FsmReport {
    evidence_kinds: u32,
    flag_aliases: u32,
    rejected_records: u32,
    affinity_changes_rejected: u32,
    failures: u32,
}

fn run_fsm() -> ExitCode {
    let mut failures = 0u32;

    let evidence_variants = [
        DomainEvidence::DirectSingleton,
        DomainEvidence::PerCpuCpuidDevice,
        DomainEvidence::ProcCpuinfoCrossChecked,
        DomainEvidence::UnverifiedFallback,
    ];
    let mut distinct_evidence = 0u32;
    for (idx, &ev) in evidence_variants.iter().enumerate() {
        let label = match ev {
            DomainEvidence::DirectSingleton => "DirectSingleton",
            DomainEvidence::PerCpuCpuidDevice => "PerCpuCpuidDevice",
            DomainEvidence::ProcCpuinfoCrossChecked => "ProcCpuinfoCrossChecked",
            DomainEvidence::LinuxHwcap => "LinuxHwcap",
            DomainEvidence::UnverifiedFallback => "UnverifiedFallback",
        };
        if label.is_empty() {
            failures += 1;
        }
        if evidence_variants[..idx].contains(&ev) {
            failures += 1;
        } else {
            distinct_evidence += 1;
        }
    }

    let local = make_v4(b"GenuineIntel", 6, 158, false);
    let mut flag_aliases = 0u32;
    if let Some(snaps) = parse_proc_cpuinfo(VALID_RECORD, &[2], &local) {
        if snaps.len() != 1 {
            failures += 1;
        } else {
            let snap = &snaps[0];
            if snap.cpuid(1, 0).ecx & (1 << 0) != 0 {
                flag_aliases += 1;
            } else {
                failures += 1;
            }
            if snap.cpuid(1, 0).ecx & (1 << 13) != 0 {
                flag_aliases += 1;
            } else {
                failures += 1;
            }
            if snap.cpuid(0x8000_0001, 0).ecx & (1 << 5) != 0 {
                flag_aliases += 1;
            } else {
                failures += 1;
            }
            if snap.cpuid(0x8000_0001, 0).ecx & (1 << 8) != 0 {
                flag_aliases += 1;
            } else {
                failures += 1;
            }
            if snap.cpuid(0x8000_0007, 0).edx & (1 << 8) != 0 {
                flag_aliases += 1;
            } else {
                failures += 1;
            }
            if parse_proc_cpuinfo(&VALID_RECORD.replace("abm", "lzcnt"), &[2], &local)
                != Some(snaps.clone())
            {
                failures += 1;
            }
            let literal_sse3 = VALID_RECORD.replace("pni", "sse3");
            if parse_proc_cpuinfo(&literal_sse3, &[2], &local).is_some() {
                failures += 1;
            }
            let literal_cx16 = VALID_RECORD.replace("cx16", "cmpxchg16b");
            if parse_proc_cpuinfo(&literal_cx16, &[2], &local).is_some() {
                failures += 1;
            }
        }
    } else {
        failures += 1;
    }

    let mut rejected_records = 0u32;
    let mut check_rejected = |text: &str, cpus: &[u32], src: &FakeCpuid| {
        if parse_proc_cpuinfo(text, cpus, src).is_none() {
            rejected_records += 1;
        } else {
            failures += 1;
        }
    };
    for line in VALID_RECORD.lines() {
        check_rejected(&VALID_RECORD.replace(line, ""), &[2], &local);
        check_rejected(&format!("{VALID_RECORD}\n{line}"), &[2], &local);
    }
    check_rejected(&format!("{VALID_RECORD}\n\n{VALID_RECORD}"), &[2], &local);
    for (old, new) in [
        ("GenuineIntel", "GenuineInte"),
        ("GenuineIntel", "GenuineInte\0"),
        ("GenuineIntel", "GenuineIn\u{e9}l"),
        ("level : 7", "level : 6"),
        ("level : 7", "level : 4294967296"),
        ("model : 158", "model : +158"),
        ("family : 6", "family : 271"),
        ("family : 6", "family : 5"),
        ("model : 158", "model : 256"),
        ("pni", "pni !"),
        ("flags : pni", "flags :"),
        ("GenuineIntel", "AuthenticAMD"),
        ("model : 158", "model : 159"),
        ("abm", "abm hypervisor"),
    ] {
        let mut mutated = VALID_RECORD.replace(old, new);
        if old == "flags : pni" {
            mutated = VALID_RECORD
                .lines()
                .map(|l| if l.starts_with("flags") { "flags :" } else { l })
                .collect::<Vec<_>>()
                .join("\n");
        }
        check_rejected(&mutated, &[2], &local);
    }
    let mut no_xcr0 = local.clone();
    no_xcr0.xcr0 = None;
    check_rejected(VALID_RECORD, &[2], &no_xcr0);

    let mut affinity_changes_rejected = 0u32;
    for bad_cpus in [&[][..], &[7], &[2, 7], &[2, 2]] {
        if parse_proc_cpuinfo(VALID_RECORD, bad_cpus, &local).is_none() {
            affinity_changes_rejected += 1;
        } else {
            failures += 1;
        }
    }
    let v3_record = VALID_RECORD
        .replace("processor : 2", "processor : 7")
        .replace("avx512vl", "unknown");
    let combined = format!("{VALID_RECORD}\n\n{v3_record}");
    if let Some(mixed) = parse_proc_cpuinfo(&combined, &[2, 7], &local) {
        let wide_common = DetectPolicy {
            wide: WidePolicy::Allow512,
            unknown_pdep: UnknownPdep::Conservative,
            domain: ExecutionDomainPolicy::CommonSubset,
        };
        let wide_strict = DetectPolicy {
            domain: ExecutionDomainPolicy::RequireHomogeneous,
            ..wide_common
        };
        if classify_domain(&mixed, wide_common) != TierId::X86V3 {
            failures += 1;
        }
        if classify_domain(&mixed, wide_strict) == TierId::Scalar {
            affinity_changes_rejected += 1;
        } else {
            failures += 1;
        }
    } else {
        failures += 1;
    }
    let mut narrow_xcr0 = local.clone();
    narrow_xcr0.xcr0 = Some(0x6);
    let strict_policy = DetectPolicy {
        wide: WidePolicy::Allow512,
        unknown_pdep: UnknownPdep::AssumeFast,
        domain: ExecutionDomainPolicy::RequireHomogeneous,
    };
    if classify_domain(&[local.clone(), narrow_xcr0], strict_policy) == TierId::Scalar {
        affinity_changes_rejected += 1;
    } else {
        failures += 1;
    }
    if classify_domain::<FakeCpuid>(&[], strict_policy) != TierId::Scalar {
        failures += 1;
    }

    let report = FsmReport {
        evidence_kinds: distinct_evidence,
        flag_aliases,
        rejected_records,
        affinity_changes_rejected,
        failures,
    };
    emit_json(&report);
    if failures == 0 {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

#[derive(Serialize)]
struct QuirksReport {
    downclocking_models: u32,
    combinations: u32,
    mismatches: u32,
}

fn run_quirks() -> ExitCode {
    const DOWNCLOCK_MODELS: [u16; 8] = [0x55, 0x6a, 0x6c, 0x7d, 0x7e, 0x8c, 0x8d, 0xa7];
    const WIDE_POLICIES: [WidePolicy; 3] =
        [WidePolicy::Max256, WidePolicy::Auto, WidePolicy::Allow512];
    const PDEP_POLICIES: [UnknownPdep; 2] = [UnknownPdep::Conservative, UnknownPdep::AssumeFast];

    let mut combinations = 0u32;
    let mut mismatches = 0u32;

    for &model in &DOWNCLOCK_MODELS {
        for hypervisor in [false, true] {
            let src = make_v4(b"GenuineIntel", 6, model, hypervisor);
            if !quirks::avoid_wide(&src) {
                mismatches += 1;
            }
            if quirks::prefer_wide(&src) {
                mismatches += 1;
            }
            for &wide in &WIDE_POLICIES {
                for &unknown_pdep in &PDEP_POLICIES {
                    let policy = DetectPolicy {
                        wide,
                        unknown_pdep,
                        domain: ExecutionDomainPolicy::CommonSubset,
                    };
                    let got = classify(&src, policy);
                    let expected = if hypervisor && unknown_pdep == UnknownPdep::Conservative {
                        TierId::X86V3SlowPdep
                    } else {
                        TierId::X86V3
                    };
                    if got == TierId::X86V4 || got != expected {
                        mismatches += 1;
                    }
                    combinations += 1;
                }
            }
        }
    }

    const POSITIVE_CONTROLS: [(&[u8; 12], u16, u16); 6] = [
        (b"AuthenticAMD", 0x19, 0x61),
        (b"AuthenticAMD", 0x1a, 0x70),
        (b"GenuineIntel", 6, 0x8f),
        (b"GenuineIntel", 6, 0xcf),
        (b"GenuineIntel", 6, 0xad),
        (b"GenuineIntel", 6, 0xae),
    ];
    for &(vendor, family, model) in &POSITIVE_CONTROLS {
        for hypervisor in [false, true] {
            let src = make_v4(vendor, family, model, hypervisor);
            if quirks::avoid_wide(&src) {
                mismatches += 1;
            }
            if quirks::prefer_wide(&src) != !hypervisor {
                mismatches += 1;
            }
            for &wide in &WIDE_POLICIES {
                let policy = DetectPolicy {
                    wide,
                    unknown_pdep: UnknownPdep::AssumeFast,
                    domain: ExecutionDomainPolicy::CommonSubset,
                };
                let expected = match wide {
                    WidePolicy::Max256 => TierId::X86V3,
                    WidePolicy::Auto => {
                        if hypervisor {
                            TierId::X86V3
                        } else {
                            TierId::X86V4
                        }
                    }
                    WidePolicy::Allow512 => TierId::X86V4,
                };
                if classify(&src, policy) != expected {
                    mismatches += 1;
                }
                combinations += 1;
            }
        }
    }

    const SLOW_PDEP_CONTROLS: [(&[u8; 12], u16, u16); 3] = [
        (b"AuthenticAMD", 0x17, 0x71),
        (b"AuthenticAMD", 0x15, 0x01),
        (b"HygonGenuine", 0x18, 0x01),
    ];
    for &(vendor, family, model) in &SLOW_PDEP_CONTROLS {
        for hypervisor in [false, true] {
            let src = make_v4(vendor, family, model, hypervisor);
            if quirks::pdep_cost(&src) != PdepCost::Slow || quirks::prefer_wide(&src) {
                mismatches += 1;
            }
            for &wide in &WIDE_POLICIES {
                let policy = DetectPolicy {
                    wide,
                    unknown_pdep: UnknownPdep::AssumeFast,
                    domain: ExecutionDomainPolicy::CommonSubset,
                };
                if classify(&src, policy) != TierId::X86V3SlowPdep {
                    mismatches += 1;
                }
                combinations += 1;
            }
        }
    }

    let report = QuirksReport {
        downclocking_models: DOWNCLOCK_MODELS.len() as u32,
        combinations,
        mismatches,
    };
    emit_json(&report);
    if mismatches == 0 {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

#[derive(Serialize)]
struct LiveReport {
    affinity_cpus: Vec<u32>,
    evidence: &'static str,
    tier: &'static str,
    auto_tier: Option<&'static str>,
    allow512_tier: Option<&'static str>,
    degraded_to_scalar: bool,
    require_homogeneous_ok: bool,
    isa_homogeneous: Option<bool>,
    error: Option<String>,
}

fn evidence_name(ev: DomainEvidence) -> &'static str {
    match ev {
        DomainEvidence::DirectSingleton => "DirectSingleton",
        DomainEvidence::PerCpuCpuidDevice => "PerCpuCpuidDevice",
        DomainEvidence::ProcCpuinfoCrossChecked => "ProcCpuinfoCrossChecked",
        DomainEvidence::LinuxHwcap => "LinuxHwcap",
        DomainEvidence::UnverifiedFallback => "UnverifiedFallback",
    }
}

fn run_live() -> ExitCode {
    let audit = HostHardwareAudit::probe();
    let affinity_cpus = match audit.affinity_cpus {
        Observed::Known(cpus) => cpus,
        Observed::Unknown | Observed::Unsupported => Vec::new(),
    };
    let isa_homogeneous = match audit.isa_homogeneous {
        Observed::Known(v) => Some(v),
        Observed::Unknown | Observed::Unsupported => None,
    };
    let base = detect_with_evidence(DetectPolicy::default());
    let strict_auto = detect_with_evidence(DetectPolicy {
        wide: WidePolicy::Auto,
        unknown_pdep: UnknownPdep::Conservative,
        domain: ExecutionDomainPolicy::RequireHomogeneous,
    });
    let strict_wide = detect_with_evidence(DetectPolicy {
        wide: WidePolicy::Allow512,
        unknown_pdep: UnknownPdep::Conservative,
        domain: ExecutionDomainPolicy::RequireHomogeneous,
    });
    match base {
        Ok(outcome) => {
            let report = LiveReport {
                affinity_cpus,
                evidence: evidence_name(outcome.evidence),
                tier: outcome.tier.id().as_str(),
                auto_tier: strict_auto.ok().map(|o| o.tier.id().as_str()),
                allow512_tier: strict_wide.ok().map(|o| o.tier.id().as_str()),
                degraded_to_scalar: outcome.degraded_to_scalar,
                require_homogeneous_ok: strict_auto.is_ok() && strict_wide.is_ok(),
                isa_homogeneous,
                error: None,
            };
            emit_json(&report);
            ExitCode::SUCCESS
        }
        Err(err) => {
            let report = LiveReport {
                affinity_cpus,
                evidence: "UnverifiedFallback",
                tier: "scalar",
                auto_tier: None,
                allow512_tier: None,
                degraded_to_scalar: true,
                require_homogeneous_ok: false,
                isa_homogeneous,
                error: Some(err.to_string()),
            };
            emit_json(&report);
            ExitCode::FAILURE
        }
    }
}

#[derive(Serialize)]
struct HwcapReport {
    target_arch: &'static str,
    neon: bool,
    sve: bool,
    sve2: bool,
}

fn run_hwcap() -> ExitCode {
    let report = HwcapReport {
        target_arch: std::env::consts::ARCH,
        neon: hwcap::neon_supported(),
        sve: hwcap::sve_supported(),
        sve2: hwcap::sve2_supported(),
    };
    emit_json(&report);
    ExitCode::SUCCESS
}

#[derive(Serialize)]
struct NegUnverifiedReport {
    baseline_accepted: u32,
    mutants_rejected: u32,
}

fn run_neg_unverified() -> ExitCode {
    let local = make_v4(b"GenuineIntel", 6, 158, false);
    let wide_strict = DetectPolicy {
        wide: WidePolicy::Allow512,
        unknown_pdep: UnknownPdep::AssumeFast,
        domain: ExecutionDomainPolicy::RequireHomogeneous,
    };
    let baseline_accepted = match parse_proc_cpuinfo(VALID_RECORD, &[2], &local) {
        Some(snaps) if classify_domain(&snaps, wide_strict) == TierId::X86V4 => 1,
        _ => 0,
    };
    let mut mutants_rejected = 0u32;
    if parse_proc_cpuinfo("processor : 2\nvendor_id : GenuineIntel", &[2], &local).is_none() {
        mutants_rejected += 1;
    }
    if parse_proc_cpuinfo(VALID_RECORD, &[], &local).is_none() {
        mutants_rejected += 1;
    }
    if classify_domain::<FakeCpuid>(&[], wide_strict) == TierId::Scalar {
        mutants_rejected += 1;
    }
    let mut v3 = local.clone();
    v3.xcr0 = Some(0x6);
    if classify_domain(&[local, v3], wide_strict) == TierId::Scalar {
        mutants_rejected += 1;
    }
    let report = NegUnverifiedReport {
        baseline_accepted,
        mutants_rejected,
    };
    emit_json(&report);
    if baseline_accepted == 1 && mutants_rejected == 4 {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

fn emit_json<T: Serialize>(value: &T) {
    match sonic_rs::to_string(value) {
        Ok(text) => println!("{text}"),
        Err(err) => eprintln!("failed to serialize json: {err}"),
    }
}

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    let mut mode: Option<String> = None;
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--mode" => match args.next() {
                Some(val) => mode = Some(val),
                None => {
                    eprintln!("--mode requires a value");
                    return ExitCode::from(2);
                }
            },
            other => {
                eprintln!("unknown argument: {other}");
                return ExitCode::from(2);
            }
        }
    }
    match mode.as_deref() {
        Some("fsm") => run_fsm(),
        Some("quirks") => run_quirks(),
        Some("live") => run_live(),
        Some("hwcap") => run_hwcap(),
        Some("neg_unverified") => run_neg_unverified(),
        other => {
            eprintln!("invalid or missing --mode: {other:?}");
            ExitCode::from(2)
        }
    }
}
