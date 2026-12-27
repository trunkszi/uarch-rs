//! Keep the comparison visible so the compiler can reuse its flags and
//! discard selections whose results are unused.

use super::Predicate;

mod sealed {
    pub trait Sealed {}
}

/// Integers that fit in one general-purpose register and support conditional move.
pub trait RegisterSelectable: Copy + sealed::Sealed {
    /// Move `if_true` into the result when `cond` is set.
    #[doc(hidden)]
    fn select_register(cond: Predicate, if_true: Self, if_false: Self) -> Self;
}

#[inline(always)]
fn select_u64(cond: u8, if_true: u64, if_false: u64) -> u64 {
    core::hint::select_unpredictable(cond != 0, if_true, if_false)
}

#[inline(always)]
fn select_u32(cond: u8, if_true: u32, if_false: u32) -> u32 {
    core::hint::select_unpredictable(cond != 0, if_true, if_false)
}

macro_rules! impl_select_wide {
    ($($ty:ty),+ $(,)?) => {$(
        impl sealed::Sealed for $ty {}
        impl RegisterSelectable for $ty {
            #[inline(always)]
            fn select_register(cond: Predicate, if_true: Self, if_false: Self) -> Self {
                select_u64(cond.bit(), if_true as u64, if_false as u64) as Self
            }
        }
    )+};
}

macro_rules! impl_select_narrow {
    ($($ty:ty),+ $(,)?) => {$(
        impl sealed::Sealed for $ty {}
        impl RegisterSelectable for $ty {
            #[inline(always)]
            fn select_register(cond: Predicate, if_true: Self, if_false: Self) -> Self {
                select_u32(cond.bit(), if_true as u32, if_false as u32) as Self
            }
        }
    )+};
}

impl_select_wide!(u64, i64);
impl_select_narrow!(u32, i32);

impl sealed::Sealed for usize {}
impl RegisterSelectable for usize {
    #[inline(always)]
    fn select_register(cond: Predicate, if_true: Self, if_false: Self) -> Self {
        #[cfg(target_pointer_width = "64")]
        {
            select_u64(cond.bit(), if_true as u64, if_false as u64) as usize
        }
        #[cfg(not(target_pointer_width = "64"))]
        {
            select_u32(cond.bit(), if_true as u32, if_false as u32) as usize
        }
    }
}

impl sealed::Sealed for isize {}
impl RegisterSelectable for isize {
    #[inline(always)]
    fn select_register(cond: Predicate, if_true: Self, if_false: Self) -> Self {
        #[cfg(target_pointer_width = "64")]
        {
            select_u64(cond.bit(), if_true as u64, if_false as u64) as isize
        }
        #[cfg(not(target_pointer_width = "64"))]
        {
            select_u32(cond.bit(), if_true as u32, if_false as u32) as isize
        }
    }
}
