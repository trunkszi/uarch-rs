use uarch::{Arch, Scalar, TierId};
use uarch_macros::multiversion;

#[multiversion]
fn unchanged<A: Arch>(arch: A) -> TierId {
    let _ = arch;
    A::TIER
}

#[multiversion(prune)]
fn selected<A: Arch>(arch: A) -> TierId {
    let _ = arch;
    A::TIER
}

#[test]
fn pruning_respects_target_baseline() {
    let scalar = Scalar::new();
    assert_eq!(unchanged(scalar), TierId::Scalar);
    let expected = TierId::compiled();
    println!("baseline {expected:?}, selected {:?}", selected(scalar));
    assert_eq!(selected(scalar), expected);
    if matches!(expected, TierId::X86V3 | TierId::X86V4) {
        // SAFETY: The compilation baseline includes the entire V3 feature list.
        let slow = unsafe { uarch::X86V3SlowPdep::new_unchecked() };
        println!("slow token selected {:?}", selected(slow));
        // SAFETY: The ordinary and slow V3 variants have identical ISA requirements.
        let fast = unsafe { uarch::X86V3::new_unchecked() };
        assert_eq!(selected(fast), expected);
        assert_eq!(unchanged(slow), TierId::X86V3SlowPdep);
        assert_eq!(
            selected(slow),
            if expected == TierId::X86V4 {
                expected
            } else {
                TierId::X86V3SlowPdep
            }
        );
    }
}

struct Cell<T>(T);
impl<T: Copy> Cell<T> {
    fn get(&self) -> T {
        self.0
    }

    #[multiversion(prune, crate = "::uarch")]
    fn repeat<A: Arch, const N: usize>(&self, arch: A) -> [T; N] {
        let _ = arch;
        [self.get(); N]
    }

    #[multiversion]
    fn set<U, A: Arch>(&mut self, arch: A, value: U)
    where
        U: Into<T>,
    {
        let _ = arch;
        self.0 = value.into();
    }

    #[multiversion]
    fn take<A: Arch>(self, arch: A) -> T {
        let _ = arch;
        self.0
    }

    #[multiversion]
    fn replace<const CHANGE: bool, A: Arch>(mut self, arch: A, value: T) -> Self {
        if CHANGE {
            self.set(arch, value);
        }
        self
    }
}

#[multiversion]
fn size<T, A: Arch, const N: usize>(arch: A) -> usize
where
    T: Copy,
{
    let _ = arch;
    core::mem::size_of::<T>() * N
}

#[test]
fn methods_forward_generic_arguments() {
    let arch = Scalar::new();
    let mut cell = Cell(5u32);
    cell.set(arch, 7u8);
    assert_eq!(cell.repeat::<_, 3>(arch), [7; 3]);
    assert_eq!(cell.replace::<true, _>(arch, 9).take(arch), 9);
    assert_eq!(size::<u16, _, 5>(arch), 10);
}

#[multiversion(prune)]
fn shorten<'a, 'b, T, const N: usize, A: Arch>(arch: A, x: &'a T) -> [&'b T; N]
where
    'a: 'b,
    T: 'a,
{
    let _ = arch;
    [x; N]
}

#[multiversion]
fn borrow<'a, A: Arch, const N: usize>(arch: A, x: &'a [u8; N]) -> &'a u8 {
    let _ = arch;
    &x[0]
}

#[test]
fn lifetime_arguments_are_inferred() {
    let arch = Scalar::new();
    let bytes = [2, 4];
    let value = borrow(arch, &bytes);
    assert_eq!(shorten::<_, 3, _>(arch, value), [&2; 3]);
}
