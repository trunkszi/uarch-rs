use uarch::{Arch, Scalar};
use uarch_macros::multiversion;

fn same_scope(value: u64) -> u64 {
    value + 1
}

#[multiversion]
fn evaluate<A: Arch>(arch: A, value: u64) -> u64 {
    assert_eq!(A::VECTOR_BYTES, <A as Arch>::VECTOR_BYTES);
    let typed: A = arch;
    same_scope(typed.bit_gather(value, u64::MAX)) + A::VECTOR_BYTES as u64
}

#[multiversion(crate = "::uarch")]
fn borrow<'a, A: Arch>(arch: A, (left, _): (&'a u64, u64)) -> &'a u64 {
    let _ = <A as Arch>::TIER;
    let _ = arch;
    left
}

mod data {
    pub type A = u64;
}

#[multiversion]
fn qualified<A: Arch>(arch: A, value: data::A) -> data::A {
    let _ = arch;
    value
}

fn main() {
    // SAFETY: Scalar requires no optional ISA support.
    let arch = unsafe { Scalar::new_unchecked() };
    assert_eq!(late::<2, _, _>(arch, &3), [&3; 2]);
    assert_eq!(early::<_, _, 3>(arch, &4), [&4; 3]);
    assert!(flag::<_, true>(arch));
    let mut slot = Slot(0u32);
    slot.write(arch, 9u8);
    assert_eq!(slot.read::<_, 2>(arch), [9; 2]);
    assert_eq!(slot.finish(arch), 9);
    assert_eq!(evaluate(arch, 6), 7);
    assert_eq!(qualified(arch, 9), 9);
    assert_eq!(*borrow(arch, (&42, 0)), 42);
}

#[multiversion]
fn late<'a, const N: usize, A: Arch, T>(arch: A, value: &'a T) -> [&'a T; N] {
    let _ = arch;
    [value; N]
}

#[multiversion(prune, crate = "::uarch")]
fn early<'a, 'b, T, A: Arch, const N: usize>(arch: A, value: &'a T) -> [&'b T; N]
where
    'a: 'b,
    T: Copy + 'a,
{
    let _ = arch;
    [value; N]
}

#[multiversion(prune)]
fn flag<A: Arch, const ON: bool = true>(arch: A) -> bool {
    let _ = arch;
    ON
}

struct Slot<T>(T);

impl<T: Copy> Slot<T> {
    fn get(&self) -> T {
        self.0
    }

    #[multiversion]
    fn read<A: Arch, const N: usize>(&self, arch: A) -> [T; N] {
        let _ = arch;
        [self.get(); N]
    }

    #[multiversion(prune)]
    fn write<U, A: Arch>(&mut self, arch: A, value: U)
    where
        U: Into<T>,
    {
        let _ = arch;
        self.0 = value.into();
    }

    #[multiversion]
    fn finish<A: Arch>(self, arch: A) -> T {
        let _ = arch;
        self.0
    }
}
