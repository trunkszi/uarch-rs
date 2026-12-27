use uarch_probes::flow::flow_select_register_cmp_u64;

#[test]
fn unsigned_comparison_selects_payload() {
    let high = 1_u64 << 63;
    for left in [0, high - 1, high, u64::MAX] {
        for right in [0, high - 1, high, u64::MAX] {
            let selected = flow_select_register_cmp_u64(left, right, high, 1);
            assert_eq!(selected, if left < right { high } else { 1 });
        }
    }
}
