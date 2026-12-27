use uarch_core::flow::predicate;

#[test]
fn select_register_picks_side() {
    assert_eq!(predicate(true).select_register(7u64, 9u64), 7);
    assert_eq!(predicate(false).select_register(7u64, 9u64), 9);
    assert_eq!(predicate(true).select_register(-3i32, 4), -3);
    assert_eq!(predicate(false).select_register(-3i64, 4), 4);
    assert_eq!(predicate(true).select(1usize, 2), 1);
    assert_eq!(predicate(false).select_register(1isize, -8), -8);
    let cond = predicate(true);
    assert_eq!(cond.select_register(11u32, 22), cond.select(11u32, 22));
}

#[test]
fn register_selection_preserves_extremes() {
    fn check<T: uarch_core::flow::RegisterSelectable + core::fmt::Debug + Eq>(lo: T, hi: T) {
        for (left, right) in [(lo, hi), (hi, lo), (lo, lo), (hi, hi)] {
            assert_eq!(predicate(true).select_register(left, right), left);
            assert_eq!(predicate(false).select_register(left, right), right);
        }
    }

    check(u32::MIN, u32::MAX);
    check(i32::MIN, i32::MAX);
    check(u64::MIN, u64::MAX);
    check(i64::MIN, i64::MAX);
    check(usize::MIN, usize::MAX);
    check(isize::MIN, isize::MAX);
}
