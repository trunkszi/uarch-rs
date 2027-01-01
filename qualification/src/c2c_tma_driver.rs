//! Hardware coherence (perf c2c), AMD Zen 4/5 raw PMU 3-point TMA, and ABBA trial driver.

use core::alloc::{GlobalAlloc, Layout};
use core::hint::{black_box, spin_loop};
use core::mem::size_of;
use core::num::NonZeroU64;
use core::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::env;
use std::process;
use std::thread;
use std::time::Instant;

use uarch_core::arithmetic::FastDivisorU64;
use uarch_core::layout::{CacheAligned, Isolated};
use uarch_detect::cpuid::{CpuidSource, HardwareCpuid, family_model};
use uarch_probes::arithmetic::fast_divisor_u64_div_branchless;
use uarch_probes::flow::flow_select_register_cmp_u64;

struct CountingMiMalloc;

static ALLOC_COUNT: AtomicU64 = AtomicU64::new(0);

// SAFETY: Delegates every allocation request directly to mimalloc::MiMalloc after a relaxed atomic increment.
unsafe impl GlobalAlloc for CountingMiMalloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        ALLOC_COUNT.fetch_add(1, Ordering::Relaxed);
        // SAFETY: The GlobalAlloc caller upholds all layout preconditions.
        unsafe { mimalloc::MiMalloc.alloc(layout) }
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        // SAFETY: The GlobalAlloc caller upholds pointer and layout validity.
        unsafe { mimalloc::MiMalloc.dealloc(ptr, layout) }
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        ALLOC_COUNT.fetch_add(1, Ordering::Relaxed);
        // SAFETY: The GlobalAlloc caller upholds all layout preconditions.
        unsafe { mimalloc::MiMalloc.alloc_zeroed(layout) }
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        ALLOC_COUNT.fetch_add(1, Ordering::Relaxed);
        // SAFETY: The GlobalAlloc caller upholds pointer, layout, and new_size preconditions.
        unsafe { mimalloc::MiMalloc.realloc(ptr, layout, new_size) }
    }
}

#[global_allocator]
static GLOBAL: CountingMiMalloc = CountingMiMalloc;

// Linux x86_64 perf_event ABI constants verified against <linux/perf_event.h>.
const PERF_TYPE_HARDWARE: u32 = 0;
const PERF_TYPE_RAW: u32 = 4;
const PERF_COUNT_HW_CPU_CYCLES: u64 = 0;
const PERF_COUNT_HW_INSTRUCTIONS: u64 = 1;
const PERF_COUNT_HW_BRANCH_INSTRUCTIONS: u64 = 4;
const PERF_COUNT_HW_BRANCH_MISSES: u64 = 5;
const PERF_FORMAT_TOTAL_TIME_ENABLED: u64 = 1;
const PERF_FORMAT_TOTAL_TIME_RUNNING: u64 = 2;
const PERF_FLAG_FD_CLOEXEC: libc::c_ulong = 8;
const PERF_EVENT_IOC_ENABLE: libc::c_ulong = 0x2400;
const PERF_EVENT_IOC_DISABLE: libc::c_ulong = 0x2401;
const PERF_IOC_FLAG_GROUP: libc::c_ulong = 1;

const FLAG_DISABLED: u64 = 1 << 0;
const FLAG_EXCLUDE_KERNEL: u64 = 1 << 5;
const FLAG_EXCLUDE_HV: u64 = 1 << 6;

// AMD Zen 4/5 raw slot events and ex_ret_ops (0xc1).
const ZEN_RAW_EVENTS: [u64; 5] = [
    0x0000_00076,
    0x0000_007aa,
    0x1_0000_01a0,
    0x1_0000_1ea0,
    0x1_0000_60a0,
];
const GENERIC_EVENTS: [u64; 5] = [
    PERF_COUNT_HW_CPU_CYCLES,
    PERF_COUNT_HW_INSTRUCTIONS,
    PERF_COUNT_HW_BRANCH_INSTRUCTIONS,
    PERF_COUNT_HW_BRANCH_MISSES,
    0x0000_000c1,
];

const MIXED_DIVISORS: [u64; 4] = [1, 3, 7, 97];

#[repr(C)]
#[derive(Clone, Copy)]
struct PerfEventAttr {
    type_: u32,
    size: u32,
    config: u64,
    sample_period: u64,
    sample_type: u64,
    read_format: u64,
    flags: u64,
    _reserved: [u64; 11],
}

const _: () = {
    assert!(size_of::<PerfEventAttr>() == 136);
    assert!(size_of::<Isolated<AtomicU64>>() == 128);
    assert!(size_of::<CacheAligned<AtomicU64>>() == 64);
};

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct PerfReading {
    value: u64,
    enabled: u64,
    running: u64,
}

struct PerfGroup {
    fds: [libc::c_int; 5],
}

impl PerfGroup {
    fn open(raw: bool) -> Result<Self, &'static str> {
        let mut fds = [-1 as libc::c_int; 5];
        for i in 0..fds.len() {
            let mut flags = FLAG_EXCLUDE_KERNEL | FLAG_EXCLUDE_HV;
            if i == 0 {
                flags |= FLAG_DISABLED;
            }
            let attr = PerfEventAttr {
                type_: if raw || i == 4 {
                    PERF_TYPE_RAW
                } else {
                    PERF_TYPE_HARDWARE
                },
                size: size_of::<PerfEventAttr>() as u32,
                config: if raw {
                    ZEN_RAW_EVENTS[i]
                } else {
                    GENERIC_EVENTS[i]
                },
                sample_period: 0,
                sample_type: 0,
                read_format: PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING,
                flags,
                _reserved: [0; 11],
            };
            let group_fd: libc::c_int = if i == 0 { -1 } else { fds[0] };
            // SAFETY: attr is a valid repr(C) perf_event_attr sized to 136 bytes; pid=0 targets the calling thread.
            let fd = unsafe {
                libc::syscall(
                    libc::SYS_perf_event_open,
                    core::ptr::from_ref(&attr),
                    0 as libc::pid_t,
                    -1 as libc::c_int,
                    group_fd,
                    PERF_FLAG_FD_CLOEXEC,
                )
            } as libc::c_int;
            if fd < 0 {
                for &open_fd in &fds[..i] {
                    if open_fd >= 0 {
                        // SAFETY: open_fd was returned by perf_event_open and is closed once.
                        unsafe {
                            libc::close(open_fd);
                        }
                    }
                }
                return Err("perf_event_open failed");
            }
            fds[i] = fd;
        }
        Ok(Self { fds })
    }

    fn control(&self, request: libc::c_ulong) {
        // SAFETY: self.fds[0] is a live perf group leader file descriptor.
        let rc = unsafe { libc::ioctl(self.fds[0], request, PERF_IOC_FLAG_GROUP) };
        if rc != 0 {
            fail("perf ioctl failed");
        }
    }

    fn read_scaled(&self) -> ([f64; 5], f64) {
        let mut counts = [0.0f64; 5];
        let mut min_active = 1.0f64;
        for (idx, &fd) in self.fds.iter().enumerate() {
            let mut reading = PerfReading::default();
            // SAFETY: reading is a plain repr(C) buffer of exact size 24 bytes for perf_event read().
            let got = unsafe {
                libc::read(
                    fd,
                    core::ptr::from_mut(&mut reading).cast::<libc::c_void>(),
                    size_of::<PerfReading>(),
                )
            };
            if got != size_of::<PerfReading>() as isize
                || reading.running == 0
                || reading.enabled == 0
            {
                fail("perf read returned incomplete or inactive counters");
            }
            let ratio = reading.running as f64 / reading.enabled as f64;
            if ratio < min_active {
                min_active = ratio;
            }
            counts[idx] = reading.value as f64 / ratio;
        }
        (counts, min_active)
    }
}

impl Drop for PerfGroup {
    fn drop(&mut self) {
        for &fd in &self.fds {
            if fd >= 0 {
                // SAFETY: Each fd in self.fds is owned by this PerfGroup and closed once.
                unsafe {
                    libc::close(fd);
                }
            }
        }
    }
}

fn fail(msg: &str) -> ! {
    eprintln!("c2c_tma_driver: {msg}");
    process::exit(1);
}

fn usage_exit(msg: &str) -> ! {
    eprintln!("usage error: {msg}");
    process::exit(2);
}

fn parse_u64(raw: &str) -> u64 {
    match raw.parse::<u64>() {
        Ok(v) => v,
        Err(_) => usage_exit("invalid integer argument"),
    }
}

fn pin(cpu: u64) {
    let Ok(cpu_idx) = usize::try_from(cpu) else {
        usage_exit("cpu index overflow");
    };
    if cpu_idx >= libc::CPU_SETSIZE as usize {
        usage_exit("cpu index exceeds CPU_SETSIZE");
    }
    // SAFETY: cpu_set_t is a plain C bitmask struct valid when zero-initialized.
    let mut set: libc::cpu_set_t = unsafe { core::mem::zeroed() };
    // SAFETY: cpu_idx is bounds-checked against CPU_SETSIZE and set is validly initialized.
    unsafe {
        libc::CPU_ZERO(&mut set);
        libc::CPU_SET(cpu_idx, &mut set);
        if libc::sched_setaffinity(0, size_of::<libc::cpu_set_t>(), &set) != 0 {
            fail("sched_setaffinity failed");
        }
    }
}

fn slot_width() -> u64 {
    let src = HardwareCpuid;
    let r0 = src.cpuid(0, 0);
    let mut vendor = [0u8; 12];
    vendor[0..4].copy_from_slice(&r0.ebx.to_le_bytes());
    vendor[4..8].copy_from_slice(&r0.edx.to_le_bytes());
    vendor[8..12].copy_from_slice(&r0.ecx.to_le_bytes());
    let (family, model) = family_model(src.cpuid(1, 0).eax);
    if &vendor == b"AuthenticAMD" {
        if family == 0x1a {
            return 8;
        }
        if family == 0x19 && ((0x10..=0x1f).contains(&model) || (0x60..=0x7f).contains(&model)) {
            return 6;
        }
    }
    fail("raw pipeline slots require an AMD Zen 4 or Zen 5 CPU");
}

#[repr(C)]
struct Packed(AtomicU64);

const _: () = {
    assert!(size_of::<Packed>() == 8);
};

trait CounterSlot: Sync {
    fn new_zero() -> Self;
    fn atomic(&self) -> &AtomicU64;
}

impl CounterSlot for Packed {
    fn new_zero() -> Self {
        Self(AtomicU64::new(0))
    }
    fn atomic(&self) -> &AtomicU64 {
        &self.0
    }
}

impl CounterSlot for CacheAligned<AtomicU64> {
    fn new_zero() -> Self {
        CacheAligned::new(AtomicU64::new(0))
    }
    fn atomic(&self) -> &AtomicU64 {
        self.get()
    }
}

impl CounterSlot for Isolated<AtomicU64> {
    fn new_zero() -> Self {
        Isolated::new(AtomicU64::new(0))
    }
    fn atomic(&self) -> &AtomicU64 {
        self.get()
    }
}

#[repr(C, align(128))]
struct SharingPair<T> {
    slots: [T; 2],
}

fn run_c2c<S: CounterSlot>(layout_name: &str, iters: u64, core0: u64, core1: u64) {
    let pair = SharingPair {
        slots: [S::new_zero(), S::new_zero()],
    };
    let ready = Isolated::new(AtomicU64::new(0));
    let go = Isolated::new(AtomicBool::new(false));
    let mut elapsed_ns = 0u64;

    thread::scope(|scope| {
        let ready_ref = ready.get();
        let go_ref = go.get();
        let s0 = pair.slots[0].atomic();
        let s1 = pair.slots[1].atomic();

        let t0 = scope.spawn(move || {
            pin(core0);
            ready_ref.fetch_add(1, Ordering::AcqRel);
            while !go_ref.load(Ordering::Acquire) {
                spin_loop();
            }
            for _ in 0..iters {
                black_box(s0.fetch_add(1, Ordering::Relaxed));
            }
        });
        let t1 = scope.spawn(move || {
            pin(core1);
            ready_ref.fetch_add(1, Ordering::AcqRel);
            while !go_ref.load(Ordering::Acquire) {
                spin_loop();
            }
            for _ in 0..iters {
                black_box(s1.fetch_add(1, Ordering::Relaxed));
            }
        });

        while ready_ref.load(Ordering::Acquire) != 2 {
            spin_loop();
        }
        let start = Instant::now();
        go_ref.store(true, Ordering::Release);
        if t0.join().is_err() || t1.join().is_err() {
            fail("c2c worker thread panicked");
        }
        elapsed_ns = start.elapsed().as_nanos().min(u128::from(u64::MAX)) as u64;
    });

    let sum = pair.slots[0]
        .atomic()
        .load(Ordering::Acquire)
        .wrapping_add(pair.slots[1].atomic().load(Ordering::Acquire));
    let expected = iters.wrapping_mul(2);
    if sum != expected || elapsed_ns == 0 {
        fail("c2c checksum or wall time invalid");
    }
    let ops_per_sec = (sum as f64) * 1e9 / (elapsed_ns as f64);
    println!(
        "{{\"layout\":\"{layout_name}\",\"spacing\":{},\"iters\":{iters},\"wall_ns\":{elapsed_ns},\"checksum\":{sum},\"ops_per_sec\":{ops_per_sec:.4}}}",
        size_of::<S>()
    );
}

#[inline(always)]
const fn splitmix64(i: u64) -> u64 {
    let mut x = i.wrapping_add(1).wrapping_mul(0x9e37_79b9_7f4a_7c15);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    x ^ (x >> 31)
}

#[inline(never)]
fn branch_take_left(a: u64) -> u64 {
    black_box(a)
}

#[inline(never)]
fn branch_take_right(b: u64) -> u64 {
    black_box(b.wrapping_add(1)).wrapping_sub(1)
}

#[inline(never)]
fn branchy_select_mutant(x: u64, y: u64, a: u64, b: u64) -> u64 {
    if x < y {
        branch_take_left(a)
    } else {
        branch_take_right(b)
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Kernel {
    Select,
    DivProbe,
    DivInline,
    Branch,
    NativeDiv,
}

const DIVISOR_TABLE: [FastDivisorU64; 4] = [
    FastDivisorU64::new(NonZeroU64::MIN),
    FastDivisorU64::new(NonZeroU64::MIN.saturating_add(2)),
    FastDivisorU64::new(NonZeroU64::MIN.saturating_add(6)),
    FastDivisorU64::new(NonZeroU64::MIN.saturating_add(96)),
];

const _: () = {
    assert!(DIVISOR_TABLE[0].divisor().get() == MIXED_DIVISORS[0]);
    assert!(DIVISOR_TABLE[1].divisor().get() == MIXED_DIVISORS[1]);
    assert!(DIVISOR_TABLE[2].divisor().get() == MIXED_DIVISORS[2]);
    assert!(DIVISOR_TABLE[3].divisor().get() == MIXED_DIVISORS[3]);
};

fn run_loop(kernel: Kernel, n: u64, offset: u64) -> u64 {
    let mut sum = 0u64;
    match kernel {
        Kernel::Select => {
            for i in 0..n {
                let x = splitmix64(i.wrapping_add(offset));
                sum = sum.wrapping_add(flow_select_register_cmp_u64(x, !x, x, !x));
            }
        }
        Kernel::Branch => {
            for i in 0..n {
                let x = splitmix64(i.wrapping_add(offset));
                sum = sum.wrapping_add(branchy_select_mutant(x, !x, x, !x));
            }
        }
        Kernel::DivProbe => {
            for i in 0..n {
                let x = splitmix64(i.wrapping_add(offset));
                let idx = (x & 3) as usize;
                sum = sum.wrapping_add(fast_divisor_u64_div_branchless(DIVISOR_TABLE[idx], x));
            }
        }
        Kernel::DivInline => {
            let table = black_box(&DIVISOR_TABLE);
            for i in 0..n {
                let x = splitmix64(i.wrapping_add(offset));
                let idx = (x & 3) as usize;
                sum = sum.wrapping_add(table[idx].div_branchless(x));
            }
        }
        Kernel::NativeDiv => {
            let table = black_box(&MIXED_DIVISORS);
            for i in 0..n {
                let x = splitmix64(i.wrapping_add(offset));
                let idx = (x & 3) as usize;
                sum = sum.wrapping_add(x / table[idx]);
            }
        }
    }
    black_box(sum)
}

fn reference_checksum(kernel: Kernel, n: u64, offset: u64) -> u64 {
    let mut sum = 0u64;
    match kernel {
        Kernel::Select | Kernel::Branch => {
            for i in 0..n {
                let x = splitmix64(i.wrapping_add(offset));
                sum = sum.wrapping_add(if x < !x { x } else { !x });
            }
        }
        Kernel::DivProbe | Kernel::DivInline | Kernel::NativeDiv => {
            for i in 0..n {
                let x = splitmix64(i.wrapping_add(offset));
                let d = MIXED_DIVISORS[(x & 3) as usize];
                sum = sum.wrapping_add(x / d);
            }
        }
    }
    sum
}

struct Sample {
    elapsed_ns: u64,
    sum: u64,
    allocs: u64,
    active: f64,
    counts: [f64; 5],
}

fn measure_with_perf(kernel: Kernel, n: u64, raw: bool, offset: u64) -> Sample {
    let group = match PerfGroup::open(raw) {
        Ok(g) => g,
        Err(msg) => fail(msg),
    };
    group.control(PERF_EVENT_IOC_ENABLE);
    let start = Instant::now();
    let before = ALLOC_COUNT.load(Ordering::Relaxed);
    let sum = run_loop(kernel, n, offset);
    let after = ALLOC_COUNT.load(Ordering::Relaxed);
    let elapsed_ns = start.elapsed().as_nanos().min(u128::from(u64::MAX)) as u64;
    group.control(PERF_EVENT_IOC_DISABLE);
    let (counts, active) = group.read_scaled();
    Sample {
        elapsed_ns,
        sum,
        allocs: after.saturating_sub(before),
        active,
        counts,
    }
}

fn measure_timing_only(kernel: Kernel, n: u64, offset: u64) -> Sample {
    let start = Instant::now();
    let before = ALLOC_COUNT.load(Ordering::Relaxed);
    let sum = run_loop(kernel, n, offset);
    let after = ALLOC_COUNT.load(Ordering::Relaxed);
    let elapsed_ns = start.elapsed().as_nanos().min(u128::from(u64::MAX)) as u64;
    Sample {
        elapsed_ns,
        sum,
        allocs: after.saturating_sub(before),
        active: 1.0,
        counts: [0.0; 5],
    }
}

fn run_pmu_3pt(kernel: Kernel, base_n: u64, width: u64) {
    // Warm up frequency, BTB, and op-cache state so all 3 points measure one steady regime.
    let _ = black_box(run_loop(kernel, base_n, 0));
    let mut rows = Vec::with_capacity(3);
    for scale in [1u64, 5, 9] {
        let n = base_n.saturating_mul(scale);
        let g = measure_with_perf(kernel, n, false, 0);
        let t = measure_with_perf(kernel, n, true, 0);
        rows.push((n, g, t));
    }
    for (n, g, t) in rows {
        let expected = reference_checksum(kernel, n, 0);
        if g.sum != expected || t.sum != expected {
            fail("pmu-3pt checksum mismatch against reference");
        }
        let active = g.active.min(t.active);
        let allocs = g.allocs.saturating_add(t.allocs);
        println!(
            "{{\"n\":{n},\"checksum\":{},\"allocs\":{allocs},\"active\":{active:.9},\"slot_width\":{width},\"cycles\":{:.4},\"instructions\":{:.4},\"branches\":{:.4},\"misses\":{:.4},\"retired\":{:.4},\"raw_cycles\":{:.4},\"dispatched\":{:.4},\"frontend\":{:.4},\"backend\":{:.4},\"smt\":{:.4}}}",
            g.sum,
            g.counts[0],
            g.counts[1],
            g.counts[2],
            g.counts[3],
            g.counts[4],
            t.counts[0],
            t.counts[1],
            t.counts[2],
            t.counts[3],
            t.counts[4],
        );
    }
}

fn run_abba(
    cand: Kernel,
    base: Kernel,
    cand_name: &str,
    base_name: &str,
    iters: u64,
    no_perf: bool,
) {
    const ROUNDS: usize = 512;
    let block = iters / (4 * ROUNDS as u64);
    if block == 0 {
        usage_exit("abba --iters must be at least 2048");
    }
    let mut times = [[0.0f64; ROUNDS * 2]; 2];
    let mut misses = [0.0f64; 2];
    let mut checksums = [0u64; 2];
    let mut allocs = [0u64; 2];

    for i in 0..ROUNDS {
        let offset = (i as u64).wrapping_mul(block);
        let mut expected = 0u64;
        for j in 0..4usize {
            let is_base = j == 1 || j == 2;
            let k = if is_base { base } else { cand };
            let sample = if no_perf {
                measure_timing_only(k, block, offset)
            } else {
                measure_with_perf(k, block, false, offset)
            };
            if j == 0 {
                expected = sample.sum;
            }
            if sample.sum != expected || sample.allocs != 0 || sample.active < 0.99 {
                fail("abba checksum, allocation, or PMU active ratio gate failed");
            }
            let slot = usize::from(is_base);
            times[slot][2 * i + (j / 2)] = sample.elapsed_ns as f64 / block as f64;
            misses[slot] += sample.counts[3];
            checksums[slot] = checksums[slot].wrapping_add(sample.sum);
            allocs[slot] = allocs[slot].saturating_add(sample.allocs);
        }
    }
    if checksums[0] != checksums[1] {
        fail("abba candidate and baseline checksum mismatch");
    }

    let names = [cand_name, base_name];
    for idx in 0..2 {
        let t = &mut times[idx];
        t.sort_by(f64::total_cmp);
        let median = (t[ROUNDS - 1] + t[ROUNDS]) * 0.5;
        let p99 = t[1013];
        let p999 = t[1022];
        let misses_per_op = misses[idx] / (block as f64 * t.len() as f64);
        println!(
            "{{\"kind\":\"{}\",\"median\":{median:.8},\"p99\":{p99:.8},\"p999\":{p999:.8},\"branch_misses_per_op\":{misses_per_op:.9},\"checksum\":{},\"allocs\":{}}}",
            names[idx], checksums[idx], allocs[idx]
        );
    }
}

fn find_arg<'a>(args: &'a [String], flag: &str) -> &'a str {
    for pair in args.windows(2) {
        if pair[0] == flag {
            return &pair[1];
        }
    }
    usage_exit("missing required CLI option");
}

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() < 2 {
        usage_exit("missing mode flag");
    }
    let no_perf = args.iter().any(|a| a == "--no-perf");
    match args[1].as_str() {
        "--c2c" => {
            if args.len() < 3 {
                usage_exit("missing --c2c layout");
            }
            let layout = args[2].as_str();
            let iters = parse_u64(find_arg(&args, "--iters"));
            let core0 = parse_u64(find_arg(&args, "--core0"));
            let core1 = parse_u64(find_arg(&args, "--core1"));
            if iters == 0 || core0 == core1 {
                usage_exit("invalid --c2c cores or iterations");
            }
            match layout {
                "isolated_128" => run_c2c::<Isolated<AtomicU64>>(layout, iters, core0, core1),
                "cache_aligned_64" => {
                    run_c2c::<CacheAligned<AtomicU64>>(layout, iters, core0, core1)
                }
                "packed_8" => run_c2c::<Packed>(layout, iters, core0, core1),
                _ => usage_exit("unknown --c2c layout"),
            }
        }
        "--pmu-3pt" => {
            if args.len() < 3 {
                usage_exit("missing --pmu-3pt probe");
            }
            let probe = args[2].as_str();
            let base_n = parse_u64(find_arg(&args, "--base-n"));
            let core = parse_u64(find_arg(&args, "--core"));
            if base_n == 0 {
                usage_exit("--base-n must be nonzero");
            }
            pin(core);
            let width = slot_width();
            let kernel = match probe {
                "flow_select_register_cmp_u64" => Kernel::Select,
                "fast_divisor_u64_div_branchless" => Kernel::DivProbe,
                "branchy_select_mutant" => Kernel::Branch,
                _ => usage_exit("unknown --pmu-3pt probe"),
            };
            run_pmu_3pt(kernel, base_n, width);
        }
        "--abba-divisor" => {
            let iters = parse_u64(find_arg(&args, "--iters"));
            let core = parse_u64(find_arg(&args, "--core"));
            pin(core);
            run_abba(
                Kernel::DivInline,
                Kernel::NativeDiv,
                "fast_divisor_u64_div_branchless",
                "native_div",
                iters,
                no_perf,
            );
        }
        "--abba-select" => {
            let iters = parse_u64(find_arg(&args, "--iters"));
            let core = parse_u64(find_arg(&args, "--core"));
            pin(core);
            run_abba(
                Kernel::Select,
                Kernel::Branch,
                "flow_select_register_cmp_u64",
                "branchy_select_mutant",
                iters,
                no_perf,
            );
        }
        "--profile" => {
            let iters = parse_u64(find_arg(&args, "--iters"));
            let core = parse_u64(find_arg(&args, "--core"));
            if iters == 0 {
                usage_exit("--iters must be nonzero");
            }
            pin(core);
            let s1 = run_loop(Kernel::Select, iters, 0);
            let s2 = run_loop(Kernel::DivProbe, iters, 0);
            println!("{s1} {s2}");
        }
        _ => usage_exit("unknown mode flag"),
    }
}
