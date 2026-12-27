use super::cpuid::intel_v4;
use uarch_detect::{
    CpuidSource, DetectPolicy, ExecutionDomainPolicy, WidePolicy, classify, classify_domain,
    host::parse_proc_cpuinfo,
};
use uarch_tiers::TierId;

pub(super) const RECORD: &str = "processor : 2
vendor_id : GenuineIntel
cpu family : 6
model : 158
cpuid level : 7
flags : pni ssse3 fma cx16 sse4_1 sse4_2 movbe popcnt xsave avx f16c bmi1 avx2 bmi2 abm avx512f avx512dq avx512cd avx512bw avx512vl";

#[test]
fn local_match_requires_allowed_cpu() {
    let local = intel_v4();
    for cpus in [&[][..], &[7], &[2, 7], &[2, 2]] {
        assert!(parse_proc_cpuinfo(RECORD, cpus, &local).is_none());
    }
    let duplicate = format!("{RECORD}\n\n{RECORD}");
    assert!(parse_proc_cpuinfo(&duplicate, &[2], &local).is_none());
    for (key, replacement) in [
        ("GenuineIntel", "AuthenticAMD"),
        ("158", "159"),
        ("family : 6", "family : 15"),
        ("avx512vl", "hypervisor"),
        ("abm", "abm hypervisor"),
        ("abm", "abm 3dnowprefetch"),
        ("xsave", "osxsave"),
        ("avx2", "avx20"),
    ] {
        let other = RECORD
            .replace(key, replacement)
            .replace("processor : 2", "processor : 7");
        assert!(
            parse_proc_cpuinfo(&format!("{RECORD}\n\n{other}"), &[7], &local).is_none(),
            "{other}"
        );
    }
}

#[test]
fn incomplete_records_fail_closed() {
    let local = intel_v4();
    let reject = |text: &str| assert!(parse_proc_cpuinfo(text, &[2], &local).is_none(), "{text}");
    for line in RECORD.lines() {
        reject(&RECORD.replace(line, ""));
        reject(&format!("{RECORD}\n{line}"));
    }
    for (a, b) in [
        ("GenuineIntel", "GenuineInte"),
        ("GenuineIntel", "GenuineInte\0"),
        ("GenuineIntel", "GenuineIn\u{e9}l"),
        ("level : 7", "level : 6"),
        ("level : 7", "level : 4294967296"),
        ("158", "+158"),
        ("family : 6", "family : 271"),
        ("family : 6", "family : 5"),
        ("158", "256"),
        ("pni", "pni !"),
    ] {
        let other = RECORD
            .replace(a, b)
            .replace("processor : 2", "processor : 7");
        assert!(
            parse_proc_cpuinfo(&format!("{RECORD}\n\n{other}"), &[2, 7], &local).is_none(),
            "{other}"
        );
    }
    reject("processor : 2\nvendor_id : GenuineIntel");
}

#[test]
fn heterogeneous_records_keep_affinity_order() -> Result<(), &'static str> {
    let other = RECORD
        .replace("processor : 2", "processor : 7")
        .replace("avx512vl", "unknown");
    let sources = parse_proc_cpuinfo(&format!("{RECORD}\n\n{other}"), &[7, 2], &intel_v4())
        .ok_or("valid records")?;
    let wide = DetectPolicy {
        wide: WidePolicy::Allow512,
        ..Default::default()
    };
    assert_eq!(classify(&sources[0], wide), TierId::X86V3);
    assert_eq!(classify(&sources[1], wide), TierId::X86V4);
    assert_eq!(classify_domain(&sources, wide), TierId::X86V3);
    assert_eq!(
        classify_domain(
            &sources,
            DetectPolicy {
                domain: ExecutionDomainPolicy::RequireHomogeneous,
                ..wide
            }
        ),
        TierId::Scalar
    );
    Ok(())
}

#[test]
fn xsave_requires_local_os_support() -> Result<(), &'static str> {
    let mut local = intel_v4();
    local.xcr0 = None;
    assert!(parse_proc_cpuinfo(RECORD, &[2], &local).is_none());
    local.entries.get_mut(&(1, 0)).ok_or("signature")?.ecx &= !(1 << 27);
    let sources = parse_proc_cpuinfo(RECORD, &[2], &local).ok_or("verified scalar")?;
    assert_eq!(sources[0].xcr0(), None);
    assert_eq!(sources[0].cpuid(1, 0).ecx & (1 << 27), 0);
    assert_eq!(
        classify_domain(&sources, DetectPolicy::default()),
        TierId::Scalar
    );
    let other = RECORD
        .replace("processor : 2", "processor : 7")
        .replace("xsave", "osxsave");
    let sources = parse_proc_cpuinfo(&format!("{RECORD}\n\n{other}"), &[2, 7], &intel_v4())
        .ok_or("mixed state")?;
    assert_eq!(sources[1].xcr0(), None);
    assert_eq!(sources[1].cpuid(1, 0).ecx & (1 << 27), 0);
    Ok(())
}
