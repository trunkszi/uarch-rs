use uarch_macros::multiversion;

#[multiversion]
fn bad<A: Arch>(arch: A)
where
    A: Copy,
{
    let _ = arch;
}

fn main() {}
