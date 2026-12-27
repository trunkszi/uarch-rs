//! Host observation and conservative capability issuance.
//!
//! Tokens describe the audited execution domain. External code must not expand
//! affinity, migrate receiving threads outside that domain, change ISA exposure,
//! or remove OS extended-register support while capabilities remain live.

pub mod cpuid;
pub mod error;
pub mod host;
pub mod hwcap;
pub mod policy;
pub mod quirks;

pub use cpuid::{CpuidRegisters, CpuidSource, HardwareCpuid};
pub use error::{AuditError, DetectError};
pub use host::{CacheLine, DomainEvidence, HostHardwareAudit, HostReport, Observed};
pub use policy::{
    DetectPolicy, ExecutionDomainPolicy, UnknownPdep, WidePolicy, classify, classify_domain,
};

use uarch_arch::{Aarch64Neon, PrefetchWrite, Scalar, Tier, X86V3, X86V3SlowPdep, X86V4};
use uarch_tiers::TierId;

/// Audits all allowed CPUs before issuing a transferable capability.
///
/// The caller must preserve the execution-domain environment contract described
/// in the crate documentation. No affinity or other system state is changed.
///
/// # Deployment & Thread Pinning
/// On Linux x86_64 a multi-CPU mask uses per-CPU CPUID devices first, then
/// kernel `/proc/cpuinfo` records checked against local CPUID and XCR0.
/// The host must expose trustworthy kernel files for the audited domain.
/// Without that evidence, [`ExecutionDomainPolicy::CommonSubset`] returns
/// `Ok(Tier::Scalar(Scalar::new()))`; [`ExecutionDomainPolicy::RequireHomogeneous`]
/// returns `Err(DetectError::UnverifiedExecutionDomain)`.
///
/// Production low-latency workers should pin their thread to one core with
/// `sched_setaffinity` or `taskset -c <cpu>` **before** calling this function.
/// A singleton mask enables direct CPUID + XGETBV verification without opening
/// `/dev/cpu/N/cpuid`. Receiving threads must remain in the audited domain.
///
/// With [`UnknownPdep::Conservative`] (the default), otherwise V3-capable
/// hypervisor guests (`CPUID.1:ECX[31] == 1`) select `X86V3SlowPdep`.
/// [`UnknownPdep::AssumeFast`] explicitly treats unknown PEXT cost as fast;
/// recognized slow-microcode CPUs still select the software path.
///
/// # Errors
/// Returns `UnverifiedExecutionDomain` when strict verification fails.
pub fn detect(policy: DetectPolicy) -> Result<Tier, DetectError> {
    detect_with_evidence(policy).map(|outcome| outcome.tier)
}

/// Capability and provenance of a single execution-domain observation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DetectOutcome {
    pub tier: Tier,
    pub evidence: DomainEvidence,
    /// False for a verified domain whose common tier is genuinely scalar.
    pub degraded_to_scalar: bool,
}

/// Like [`detect`], with explicit evidence and fallback status.
///
/// # Errors
/// Returns [`DetectError::UnverifiedExecutionDomain`] if strict verification fails.
pub fn detect_with_evidence(policy: DetectPolicy) -> Result<DetectOutcome, DetectError> {
    #[cfg(target_arch = "x86_64")]
    let domain = match host::execution_domain_with_evidence(host::affinity_cpus().as_deref()) {
        Some((sources, evidence)) => {
            let first = sources
                .first()
                .ok_or(DetectError::UnverifiedExecutionDomain)?;
            if policy.domain == ExecutionDomainPolicy::RequireHomogeneous
                && !sources.iter().all(|src| cpuid::same_isa(first, src))
            {
                return Err(DetectError::UnverifiedExecutionDomain);
            }
            Some((classify_domain(&sources, policy), evidence))
        }
        None => None,
    };
    #[cfg(target_arch = "aarch64")]
    let domain =
        hwcap::neon_supported().then_some((TierId::Aarch64Neon, DomainEvidence::LinuxHwcap));
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    let domain = None;
    let (id, evidence) = match domain {
        Some(pair) => pair,
        None if policy.domain == ExecutionDomainPolicy::CommonSubset => {
            (TierId::Scalar, DomainEvidence::UnverifiedFallback)
        }
        None => return Err(DetectError::UnverifiedExecutionDomain),
    };

    // SAFETY: Only real, complete execution-domain evidence reaches a non-scalar
    // arm; Scalar uses the compilation target's universal baseline.
    let tier = unsafe {
        match id {
            TierId::Scalar => Tier::Scalar(Scalar::new()),
            TierId::X86V3 => Tier::X86V3(X86V3::new_unchecked()),
            TierId::X86V3SlowPdep => Tier::X86V3SlowPdep(X86V3SlowPdep::new_unchecked()),
            TierId::X86V4 => Tier::X86V4(X86V4::new_unchecked()),
            TierId::Aarch64Neon => Tier::Aarch64Neon(Aarch64Neon::new_unchecked()),
        }
    };
    Ok(DetectOutcome {
        tier,
        evidence,
        degraded_to_scalar: evidence == DomainEvidence::UnverifiedFallback,
    })
}

/// Issues a [`PrefetchWrite`] capability after checking the execution domain.
/// On x86_64, verifies PREFETCHW (`CPUID 0x8000_0001:ECX[8]`) on every execution CPU.
/// The same lifetime and affinity contract as [`detect`] applies.
///
/// # Deployment & Thread Pinning
/// Multi-CPU masks use the same device and kernel evidence as [`detect`].
/// Pin the worker thread using `sched_setaffinity` or `taskset -c <cpu>` before
/// detection to use direct singleton CPU verification without these device files.
/// Missing domain evidence returns `Err(DetectError::UnverifiedExecutionDomain)`;
/// this function has no Scalar fallback. The audited domain must remain valid
/// for receiving threads too. PEXT cost policy affects [`detect`]'s tier choice,
/// not this independent write-prefetch capability.
///
/// # Errors
/// Returns `UnverifiedExecutionDomain` if any allowed CPU cannot be verified,
/// or `Unsupported` if at least one CPU lacks write-prefetch support.
pub fn detect_prefetch_write() -> Result<PrefetchWrite, DetectError> {
    #[cfg(target_arch = "x86_64")]
    {
        let (sources, _) = host::execution_domain_with_evidence(host::affinity_cpus().as_deref())
            .ok_or(DetectError::UnverifiedExecutionDomain)?;
        if sources.is_empty() {
            return Err(DetectError::UnverifiedExecutionDomain);
        }
        if !sources.iter().all(cpuid::prefetch_write_supported) {
            return Err(DetectError::Unsupported);
        }
        // SAFETY: Each CPU in the real execution-domain snapshot reports
        // PREFETCHW (CPUID 0x8000_0001:ECX[8]).
        Ok(unsafe { PrefetchWrite::new_unchecked() })
    }
    #[cfg(target_arch = "aarch64")]
    {
        Ok(PrefetchWrite::new())
    }
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    {
        Err(DetectError::Unsupported)
    }
}
