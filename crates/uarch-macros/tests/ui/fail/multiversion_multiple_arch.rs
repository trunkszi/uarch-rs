use uarch_macros::multiversion;

#[multiversion]
fn bad<T: Arch, A: Arch>(arch: A, extra: T) {}

fn main() {}
