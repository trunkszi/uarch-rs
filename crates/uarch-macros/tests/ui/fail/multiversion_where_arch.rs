use uarch_macros::multiversion;

#[multiversion]
fn bad<A: Arch, T>(arch: A, value: T) where T: Arch {}

fn main() {}
