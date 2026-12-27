use uarch_macros::multiversion;

#[multiversion]
fn bad<A: uarch::Arch, T>(arch: A, value: T)
where
    T: From<wrapped!(Option<A>)>,
{
    let _ = (arch, value);
}

fn main() {}
