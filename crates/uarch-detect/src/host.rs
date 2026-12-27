//! Read-only host evidence for capability detection.
//!
//! # Deployment & Thread Pinning
//! Multi-CPU Linux x86_64 audits prefer per-CPU CPUID devices and otherwise
//! cross-check kernel CPU records against local CPUID and XCR0. Unverified
//! observations remain [`Observed::Unknown`].
//! Pin latency-sensitive worker threads with `sched_setaffinity` or
//! `taskset -c <cpu>` before calling [`crate::detect`] so singleton CPUID/XGETBV
//! verification can avoid these devices. This auditor never changes affinity.
//! See [`crate::detect`] for Scalar fallback and strict-domain error semantics.

#[cfg(target_arch = "x86_64")]
use crate::HardwareCpuid;
use crate::{
    CpuidRegisters, CpuidSource,
    cpuid::{self, CpuidSnapshot},
};

/// How the execution domain was verified, or why only baseline code is usable.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DomainEvidence {
    DirectSingleton,
    PerCpuCpuidDevice,
    ProcCpuinfoCrossChecked,
    LinuxHwcap,
    UnverifiedFallback,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Observed<T> {
    Known(T),
    Unknown,
    Unsupported,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CacheLine {
    pub cpu: u32,
    pub level: u8,
    pub bytes: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HugePageConfig {
    pub size_kib: u64,
    pub total: u64,
    pub free: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SmtSiblings {
    pub cpu: u32,
    pub siblings: Vec<u32>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HostReport {
    pub affinity_cpus: Observed<Vec<u32>>,
    pub isa_homogeneous: Observed<bool>,
    pub cache_lines: Observed<Vec<CacheLine>>,
    pub smt_active: Observed<bool>,
    pub smt_siblings: Observed<Vec<SmtSiblings>>,
    pub huge_pages: Observed<HugePageConfig>,
    pub invariant_tsc: Observed<bool>,
}

pub struct HostHardwareAudit;

impl HostHardwareAudit {
    /// Observes host evidence without changing affinity, huge pages or CPU state.
    pub fn probe() -> HostReport {
        let cpus = affinity_cpus();
        #[cfg(target_arch = "x86_64")]
        let (isa_homogeneous, invariant_tsc) = match execution_domain_with_evidence(cpus.as_deref())
        {
            Some((sources, _)) => (
                option_observed(
                    sources
                        .first()
                        .map(|first| sources.iter().all(|src| cpuid::same_isa(first, src))),
                ),
                Observed::Known(sources.iter().all(|src| {
                    cpuid::available(src, 0x8000_0007) && src.power_management.edx & (1 << 8) != 0
                })),
            ),
            None => (Observed::Unknown, Observed::Unknown),
        };
        #[cfg(target_arch = "aarch64")]
        let (isa_homogeneous, invariant_tsc) = (
            option_observed(crate::hwcap::neon_supported().then_some(true)),
            Observed::Unsupported,
        );
        #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
        let (isa_homogeneous, invariant_tsc) = (Observed::Unsupported, Observed::Unsupported);
        HostReport {
            isa_homogeneous,
            cache_lines: option_observed(cpus.as_deref().and_then(cache_lines)),
            smt_active: option_observed(
                read_number("/sys/devices/system/cpu/smt/active").map(|n| n != 0),
            ),
            smt_siblings: option_observed(cpus.as_deref().and_then(smt_siblings)),
            affinity_cpus: option_observed(cpus),
            huge_pages: option_observed(huge_pages()),
            invariant_tsc,
        }
    }
}

fn option_observed<T>(value: Option<T>) -> Observed<T> {
    match value {
        Some(value) => Observed::Known(value),
        None => Observed::Unknown,
    }
}

pub(crate) fn affinity_cpus() -> Option<Vec<u32>> {
    #[cfg(target_os = "linux")]
    {
        unsafe extern "C" {
            fn sched_getaffinity(
                pid: core::ffi::c_int,
                size: usize,
                mask: *mut core::ffi::c_void,
            ) -> core::ffi::c_int;
        }
        // The kernel may have a CPU mask larger than libc's fixed cpu_set_t.
        for bytes in [128, 256, 512, 1024, 2048, 4096, 8192] {
            let mut mask = vec![0usize; bytes / core::mem::size_of::<usize>()];
            // SAFETY: The vector owns bytes writable bytes aligned as machine words.
            let rc = unsafe { sched_getaffinity(0, bytes, mask.as_mut_ptr().cast()) };
            if rc == 0 {
                let mut cpus = Vec::new();
                for (word_index, word) in mask.into_iter().enumerate() {
                    for bit in 0..usize::BITS {
                        if word & (1usize << bit) != 0 {
                            cpus.push((word_index * usize::BITS as usize + bit as usize) as u32);
                        }
                    }
                }
                return (!cpus.is_empty()).then_some(cpus);
            }
            if std::io::Error::last_os_error().raw_os_error() != Some(22) {
                return None;
            }
        }
        None
    }
    #[cfg(not(target_os = "linux"))]
    {
        None
    }
}

#[cfg(target_arch = "x86_64")]
pub(crate) fn execution_domain_with_evidence(
    before: Option<&[u32]>,
) -> Option<(Vec<CpuidSnapshot>, DomainEvidence)> {
    let before = before?;
    let domain = match before {
        [] => return None,
        [_] => (
            vec![CpuidSnapshot::from_source(&HardwareCpuid)],
            DomainEvidence::DirectSingleton,
        ),
        #[cfg(target_os = "linux")]
        _ => {
            let xcr0 = HardwareCpuid.xcr0();
            match before
                .iter()
                .map(|&cpu| remote_snapshot(cpu, xcr0))
                .collect::<Option<Vec<_>>>()
            {
                Some(sources) => (sources, DomainEvidence::PerCpuCpuidDevice),
                None => {
                    let text = std::fs::read_to_string("/proc/cpuinfo").ok()?;
                    (
                        parse_proc_cpuinfo(&text, before, &HardwareCpuid)?,
                        DomainEvidence::ProcCpuinfoCrossChecked,
                    )
                }
            }
        }
        #[cfg(not(target_os = "linux"))]
        _ => return None,
    };
    (affinity_cpus()? == before).then_some(domain)
}

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
fn remote_registers(file: &std::fs::File, leaf: u32) -> Option<crate::CpuidRegisters> {
    use std::os::unix::fs::FileExt;
    let mut bytes = [0; 16];
    file.read_exact_at(&mut bytes, u64::from(leaf)).ok()?;
    let mut r = [0u32; 4];
    for (value, chunk) in r.iter_mut().zip(bytes.as_chunks::<4>().0) {
        *value = u32::from_le_bytes(*chunk);
    }
    Some(crate::CpuidRegisters {
        eax: r[0],
        ebx: r[1],
        ecx: r[2],
        edx: r[3],
    })
}

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
fn remote_snapshot(cpu: u32, xcr0: Option<u64>) -> Option<CpuidSnapshot> {
    // The CPUID driver executes on the named CPU without changing caller affinity.
    // XCR0 is the calling thread's OS-managed extended-state configuration; all
    // remote CPUs must additionally report OSXSAVE before that state can qualify.
    let file = std::fs::File::open(format!("/dev/cpu/{cpu}/cpuid")).ok()?;
    Some(CpuidSnapshot {
        basic: remote_registers(&file, 0)?,
        signature: remote_registers(&file, 1)?,
        structured: remote_registers(&file, 7)?,
        extended: remote_registers(&file, 0x8000_0000)?,
        extended_features: remote_registers(&file, 0x8000_0001)?,
        power_management: remote_registers(&file, 0x8000_0007)?,
        xcr0,
    })
}

fn read_number(path: impl AsRef<std::path::Path>) -> Option<u64> {
    std::fs::read_to_string(path).ok()?.trim().parse().ok()
}

fn cache_lines(cpus: &[u32]) -> Option<Vec<CacheLine>> {
    let mut lines = Vec::new();
    for cpu in cpus {
        let entries = std::fs::read_dir(format!("/sys/devices/system/cpu/cpu{cpu}/cache")).ok()?;
        let start = lines.len();
        for entry in entries {
            let entry = entry.ok()?;
            if !entry.file_name().to_str()?.starts_with("index") {
                continue;
            }
            let path = entry.path();
            let level = u8::try_from(read_number(path.join("level"))?).ok()?;
            let bytes = u32::try_from(read_number(path.join("coherency_line_size"))?).ok()?;
            if bytes == 0 {
                return None;
            }
            lines.push(CacheLine {
                cpu: *cpu,
                level,
                bytes,
            });
        }
        if lines.len() == start {
            return None;
        }
    }
    lines.sort_by_key(|line| (line.cpu, line.level, line.bytes));
    Some(lines)
}

fn parse_cpu_list(text: &str) -> Option<Vec<u32>> {
    let mut result = Vec::new();
    for part in text.trim().split(',') {
        let mut ends = part.split('-');
        let first: u32 = ends.next()?.parse().ok()?;
        let last = match ends.next() {
            Some(last) => last.parse().ok()?,
            None => first,
        };
        if first > last || last > 65535 || ends.next().is_some() {
            return None;
        }
        result.extend(first..=last);
    }
    result.sort_unstable();
    result.dedup();
    Some(result)
}

fn smt_siblings(cpus: &[u32]) -> Option<Vec<SmtSiblings>> {
    cpus.iter()
        .map(|cpu| {
            let text = std::fs::read_to_string(format!(
                "/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"
            ))
            .ok()?;
            Some(SmtSiblings {
                cpu: *cpu,
                siblings: parse_cpu_list(&text)?,
            })
        })
        .collect()
}

fn huge_pages() -> Option<HugePageConfig> {
    let text = std::fs::read_to_string("/proc/meminfo").ok()?;
    let value = |key: &str| -> Option<u64> {
        text.lines().find_map(|line| {
            let rest = line.strip_prefix(key)?;
            rest.split_whitespace().next()?.parse().ok()
        })
    };
    Some(HugePageConfig {
        size_kib: value("Hugepagesize:")?,
        total: value("HugePages_Total:")?,
        free: value("HugePages_Free:")?,
    })
}

/// Reconstruct observations in affinity order, without issuing capabilities.
///
/// Reject incomplete or ambiguous records and require a local match among
/// allowed CPUs. The sampled thread may migrate between any two reads.
/// Records must advertise at least leaf 7 for the structured feature check.
/// Only flags used for classification, write prefetch and TSC are reconstructed.
pub fn parse_proc_cpuinfo<S: CpuidSource>(
    cpuinfo: &str,
    allowed_cpus: &[u32],
    local: &S,
) -> Option<Vec<CpuidSnapshot>> {
    use std::collections::BTreeMap;
    if allowed_cpus.is_empty() {
        return None;
    }
    let local = CpuidSnapshot::from_source(local);
    let mut records = BTreeMap::new();
    for block in cpuinfo.split("\n\n").filter(|b| !b.trim().is_empty()) {
        let (cpu, snapshot) = parse_record(block, &local)?;
        if records.insert(cpu, snapshot).is_some() {
            return None;
        }
    }
    let sources = allowed_cpus
        .iter()
        .map(|cpu| records.remove(cpu))
        .collect::<Option<Vec<_>>>()?;
    sources
        .iter()
        .any(|src| {
            cpuid::vendor(src) == cpuid::vendor(&local)
                && cpuid::family_model(src.signature.eax)
                    == cpuid::family_model(local.signature.eax)
                && (src.signature.ecx ^ local.signature.ecx) & (1 << 31) == 0
                && cpuid::same_isa(src, &local)
        })
        .then_some(sources)
}

fn parse_record(block: &str, local: &CpuidSnapshot) -> Option<(u32, CpuidSnapshot)> {
    let mut fields = [None; 6];
    for line in block.lines().filter(|l| !l.trim().is_empty()) {
        let (key, value) = line.split_once(':')?;
        let index = match key.trim() {
            "processor" => 0,
            "vendor_id" => 1,
            "cpu family" => 2,
            "model" => 3,
            "cpuid level" => 4,
            "flags" => 5,
            _ => continue,
        };
        if fields[index].replace(value.trim()).is_some() {
            return None;
        }
    }
    let [
        Some(cpu),
        Some(vendor),
        Some(family),
        Some(model),
        Some(level),
        Some(flags),
    ] = fields
    else {
        return None;
    };
    if ![cpu, family, model, level]
        .iter()
        .all(|v| v.bytes().all(|b| b.is_ascii_digit()))
    {
        return None;
    }
    let cpu = cpu.parse::<u32>().ok()?;
    let eax = cpuid::encode_family_model(family.parse().ok()?, model.parse().ok()?)?;
    let level = level.parse().ok()?;
    if level < 7 || !vendor.bytes().all(|b| b.is_ascii_graphic() || b == b' ') || flags.is_empty() {
        return None;
    }
    let ([ebx, edx, ecx], []) = vendor.as_bytes().as_chunks::<4>() else {
        return None;
    };
    let mut snapshot = CpuidSnapshot {
        basic: CpuidRegisters {
            eax: level,
            ebx: u32::from_le_bytes(*ebx),
            edx: u32::from_le_bytes(*edx),
            ecx: u32::from_le_bytes(*ecx),
        },
        signature: CpuidRegisters {
            eax,
            ..Default::default()
        },
        structured: Default::default(),
        extended: CpuidRegisters {
            eax: 0x8000_0007,
            ..Default::default()
        },
        extended_features: Default::default(),
        power_management: Default::default(),
        xcr0: None,
    };
    for flag in flags.split_ascii_whitespace() {
        if !flag
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
        {
            return None;
        }
        set_flag(&mut snapshot, flag);
    }
    // Linux exposes XSAVE in flags but only local OS state proves OSXSAVE.
    if snapshot.signature.ecx & (1 << 26) != 0
        && local.signature.ecx & (3 << 26) == 3 << 26
        && local.xcr0.is_some()
    {
        snapshot.signature.ecx |= 1 << 27;
        snapshot.xcr0 = local.xcr0;
    }
    Some((cpu, snapshot))
}

fn set_flag(src: &mut CpuidSnapshot, flag: &str) {
    let name = match flag {
        "pni" => "sse3",
        "cx16" => "cmpxchg16b",
        "sse4_1" => "sse4.1",
        "sse4_2" => "sse4.2",
        "abm" => "lzcnt",
        "sse3" | "cmpxchg16b" | "sse4.1" | "sse4.2" => return,
        "hypervisor" => {
            src.signature.ecx |= 1 << 31;
            return;
        }
        "3dnowprefetch" => {
            src.extended_features.ecx |= 1 << 8;
            return;
        }
        "nonstop_tsc" => {
            src.power_management.edx |= 1 << 8;
            return;
        }
        other => other,
    };
    match cpuid::feature_location(name) {
        Some((1, 2, bit)) => src.signature.ecx |= 1 << bit,
        Some((7, 1, bit)) => src.structured.ebx |= 1 << bit,
        Some((0x8000_0001, 2, bit)) => src.extended_features.ecx |= 1 << bit,
        _ => {}
    }
}
