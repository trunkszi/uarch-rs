use uarch_macros::multiversion;

struct Slot;
impl Slot {
    #[multiversion]
    fn bad<A: Arch>(self: Box<Self>, arch: A) {}
}

fn main() {}
