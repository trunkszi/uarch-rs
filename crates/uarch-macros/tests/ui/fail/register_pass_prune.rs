use uarch_macros::register_pass;

#[register_pass(prune)]
struct Bad { value: u64 }

fn main() {}
