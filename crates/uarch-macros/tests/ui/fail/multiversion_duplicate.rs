use uarch_macros::multiversion;

#[multiversion(prune, prune)]
fn bad<A: Arch>(arch: A) {}

fn main() {}
