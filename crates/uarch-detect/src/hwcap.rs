//! Read-only observations of the Linux AArch64 process capability set.
//! Other targets return false without consulting the auxiliary vector.

#[cfg(all(target_os = "linux", target_arch = "aarch64"))]
mod auxv {
    use core::ffi::c_ulong;

    const AT_HWCAP: c_ulong = 16;
    const AT_HWCAP2: c_ulong = 26;

    unsafe extern "C" {
        fn getauxval(kind: c_ulong) -> c_ulong;
    }

    pub(super) fn hwcap() -> c_ulong {
        // SAFETY: AT_HWCAP is a read-only libc query with no pointer inputs.
        unsafe { getauxval(AT_HWCAP) }
    }

    pub(super) fn hwcap2() -> c_ulong {
        // SAFETY: AT_HWCAP2 is a read-only libc query with no pointer inputs.
        unsafe { getauxval(AT_HWCAP2) }
    }
}

/// Whether Linux advertises NEON for this process.
pub fn neon_supported() -> bool {
    #[cfg(all(target_os = "linux", target_arch = "aarch64"))]
    {
        auxv::hwcap() & (1 << 1) != 0
    }
    #[cfg(not(all(target_os = "linux", target_arch = "aarch64")))]
    {
        false
    }
}

/// Whether Linux advertises SVE for this process.
pub fn sve_supported() -> bool {
    #[cfg(all(target_os = "linux", target_arch = "aarch64"))]
    {
        auxv::hwcap() & (1 << 22) != 0
    }
    #[cfg(not(all(target_os = "linux", target_arch = "aarch64")))]
    {
        false
    }
}

/// Whether Linux advertises both SVE and its SVE2 extension.
pub fn sve2_supported() -> bool {
    #[cfg(all(target_os = "linux", target_arch = "aarch64"))]
    {
        sve_supported() && auxv::hwcap2() & (1 << 1) != 0
    }
    #[cfg(not(all(target_os = "linux", target_arch = "aarch64")))]
    {
        false
    }
}
