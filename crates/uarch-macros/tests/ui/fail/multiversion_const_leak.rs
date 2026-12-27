use uarch_macros::multiversion;

#[multiversion]
fn bad<A: Arch, const N: usize = { A::VECTOR_BYTES }>(arch: A) {}

fn main() {}
