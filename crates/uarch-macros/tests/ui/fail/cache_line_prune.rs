use uarch_macros::cache_line;

#[cache_line(prune)]
struct Bad { value: u64 }

fn main() {}
