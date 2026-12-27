use uarch_detect::hwcap::{sve_supported, sve2_supported};

#[test]
fn sve2_requires_sve() {
    assert!(!sve2_supported() || sve_supported());
    #[cfg(all(target_os = "linux", target_arch = "aarch64"))]
    {
        assert_eq!(
            sve_supported(),
            std::arch::is_aarch64_feature_detected!("sve")
        );
        assert_eq!(
            sve2_supported(),
            std::arch::is_aarch64_feature_detected!("sve2")
        );
    }
    #[cfg(not(all(target_os = "linux", target_arch = "aarch64")))]
    {
        assert!(!sve_supported());
        assert!(!sve2_supported());
    }
}
