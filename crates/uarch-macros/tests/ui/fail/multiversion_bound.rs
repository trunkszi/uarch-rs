use uarch_macros::multiversion;

#[multiversion]
fn bad<T: Into<Option<A>>, A: Arch>(arch: A, value: T) {}

fn main() {}
