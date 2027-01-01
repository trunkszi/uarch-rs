"""Offline unit tests for Pillar 1 (abi_codegen_matrix) and Pillar 2 (compile_contract) auditors."""
import json
from pathlib import Path

import ledger
import pytest
import run_abi_codegen_matrix as p1
import run_compile_contract as p2


# Pillar 1: gate.rs parser & cargo artifact resolver


def test_parse_gates_rs_reads_all_36_x86_gates():
    text = (ledger.REPOSITORY / "crates/uarch-probes/src/gate.rs").read_text(encoding="utf-8")
    gates = p1.parse_gates_rs(text)
    assert len(gates) >= 36
    by_sym = {g["symbol"]: g for g in gates}
    assert by_sym["cold_sink_body"]["section"] == ".text.unlikely"
    assert by_sym["register_pair"]["abi"] == "Registers"
    assert by_sym["register_pressure_control"]["abi"] == "MemoryControl"
    assert by_sym["flow_select_register_cmp_u64"]["max_instructions"] == 4
    assert "Div" in by_sym["fast_divisor_u64_div_branchless"]["deny"]
    assert "Pext" in by_sym["x86_v3_gather"]["require"]
    assert by_sym["fast_divisor_u64_div_branchless"]["mca"]["max_rthroughput"] == 4.4


def test_parse_cargo_emitted_resolves_sidecars(tmp_path):
    manifest = tmp_path / "crates/uarch-probes/Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    rlib = out / "libuarch_probes-abc.rlib"
    obj = out / "uarch_probes-abc.o"
    ir = out / "uarch_probes-abc.ll"
    asm = out / "uarch_probes-abc.s"
    for f in (rlib, obj, ir, asm):
        f.write_text("stub", encoding="utf-8")
    lines = "\n".join([
        json.dumps({
            "reason": "compiler-artifact",
            "manifest_path": str(manifest),
            "target": {"name": "uarch_probes"},
            "filenames": [str(rlib)],
        }),
        json.dumps({"reason": "build-finished", "success": True}),
    ])
    art = p1.parse_cargo_emitted(lines, manifest, "uarch_probes")
    assert art == {"o": obj, "ll": ir, "s": asm, "rlib": rlib}


# Pillar 1: ASM, nm, readobj, size, IR, branch weights, MCA, aarch64, FFI layout auditors


def test_audit_asm_gates_accepts_clean_and_rejects_mutants():
    gates = [
        {
            "symbol": "flow_select_register_cmp_u64",
            "deny": ["Jcc", "Call"],
            "require": [],
            "max_instructions": 4,
            "abi": "Unchecked",
            "section": None,
        },
        {
            "symbol": "fast_divisor_u64_div_branchless",
            "deny": ["Jcc", "Div", "Idiv", "Call"],
            "require": [],
            "max_instructions": None,
            "abi": "Unchecked",
            "section": None,
        },
        {
            "symbol": "register_pair",
            "deny": [],
            "require": [],
            "max_instructions": None,
            "abi": "Registers",
            "section": None,
        },
        {
            "symbol": "x86_v3_gather",
            "deny": [],
            "require": ["Pext"],
            "max_instructions": None,
            "abi": "Unchecked",
            "section": None,
        },
    ]
    budgets = {
        "flow_select_register_cmp_u64": {"max_instructions": 4, "forbidden": ["jcc", "setb", "test"]},
    }
    clean_dump = """
0000000000000000 <flow_select_register_cmp_u64>:
       0: cmpq %rsi, %rdi
       3: cmovbq %rdx, %rcx
       7: movq %rcx, %rax
       a: retq

0000000000000010 <fast_divisor_u64_div_branchless>:
      10: mulq %rdx
      13: shrq %cl, %rax
      16: retq

0000000000000020 <register_pair>:
      20: leaq 1(%rdi), %rax
      24: leaq 2(%rsi), %rdx
      28: retq

0000000000000030 <x86_v3_gather>:
      30: pextq %rsi, %rdi, %rax
      35: retq
"""
    violations, stats = p1.audit_asm_gates(clean_dump, gates, extra_budgets=budgets)
    assert violations == []
    assert stats["flow_select_register_cmp_u64"] == 4

    bad_dump = """
0000000000000000 <flow_select_register_cmp_u64>:
       0: cmpq %rsi, %rdi
       3: setb %al
       6: testb %al, %al
       8: cmovneq %rdx, %rcx
       c: movq %rcx, %rax
       f: retq

0000000000000010 <fast_divisor_u64_div_branchless>:
      10: xorl %edx, %edx
      12: divq %rsi
      15: retq

0000000000000020 <register_pair>:
      20: pushq %rbp
      21: movq 8(%rsp), %rax
      26: popq %rbp
      27: retq

0000000000000030 <x86_v3_gather>:
      30: movq %rdi, %rax
      33: retq
"""
    bad_v, _ = p1.audit_asm_gates(bad_dump, gates, extra_budgets=budgets)
    assert any("flow_select_register_cmp_u64" in v and "exceeds limit" in v for v in bad_v)
    assert any("flow_select_register_cmp_u64" in v and "setb" in v for v in bad_v)
    assert any("flow_select_register_cmp_u64" in v and "test" in v for v in bad_v)
    assert any("fast_divisor_u64_div_branchless" in v and "Div" in v for v in bad_v)
    assert any("register_pair" in v and "stack frame or spill" in v for v in bad_v)
    assert any("x86_v3_gather" in v and "missing required Pext" in v for v in bad_v)


def test_audit_nm_readobj_and_size():
    gates = [
        {"symbol": "hot_fn", "deny": ["Call"], "require": [], "abi": "Registers", "section": None},
        {"symbol": "cold_fn", "deny": [], "require": [], "abi": "Unchecked", "section": ".text.unlikely"},
    ]
    nm_ok = "hot_fn T 0 18\ncold_fn T 18 10\n"
    nm_v, sizes = p1.audit_nm_symbols(nm_ok, gates)
    assert nm_v == [] and sizes == {"hot_fn": 0x18, "cold_fn": 0x10}

    nm_bad = "hot_fn T 0 0\ncold_fn D 18 10\n"
    assert len(p1.audit_nm_symbols(nm_bad, gates)[0]) == 2

    readobj_ok = """
Sections [
  Section { Name: .text.hot_fn }
  Section { Name: .text.unlikely.cold_fn }
]
Relocations [
  Section (5) .rela.text.hot_fn {
    0x4 R_X86_64_PC32 .rodata.cst8 0xFFFFFFFFFFFFFFFC
  }
]
Symbols [
  Symbol {
    Name: hot_fn (1)
    Value: 0x0
    Size: 24
    Section: .text.hot_fn (3)
  }
  Symbol {
    Name: cold_fn (2)
    Value: 0x0
    Size: 16
    Section: .text.unlikely.cold_fn (4)
  }
]
"""
    assert p1.audit_readobj_report(readobj_ok, gates) == []

    readobj_bad = readobj_ok.replace(".text.unlikely.cold_fn", ".text.cold_fn").replace(
        ".rodata.cst8", "external_panic_fn"
    ) + "\n.gcc_except_table\n"
    ro_v = p1.audit_readobj_report(readobj_bad, gates)
    assert any(".gcc_except_table" in v for v in ro_v)
    assert any("cold_fn" in v and "outside" in v for v in ro_v)
    assert any("hot_fn" in v and "unexpected hot leaf relocation" in v for v in ro_v)

    sysv_ok = "section size addr\n.text.hot_fn 24 0\n.text.unlikely 16 0\n"
    sz_v, total = p1.audit_size_report(sysv_ok)
    assert sz_v == [] and total == 40
    assert p1.audit_size_report("section size addr\n.text 99999 0\n", max_text_bytes=32768)[0]


def test_audit_ir_abi_div_and_branch_weights():
    gates = [
        {"symbol": "register_pair", "abi": "Registers"},
        {"symbol": "register_pressure_control", "abi": "MemoryControl"},
        {"symbol": "fast_divisor_u64_div_branchless", "abi": "Unchecked"},
    ]
    good_ir = """
define { i64, i64 } @register_pair(i64 %0, i64 %1) {
  ret { i64, i64 } undef
}
define { i64, i64 } @register_pressure_control(i64 %a, ptr byval([16 x i8]) %p) {
  ret { i64, i64 } undef
}
define i64 @fast_divisor_u64_div_branchless(i64 %n) {
  %r = mul i64 %n, 3
  ret i64 %r
}
define i64 @flow_likely(i1 %c, i64 %v) {
  br i1 %c, label %t, label %f, !prof !10
t:
  ret i64 %v
f:
  ret i64 0
}
define i64 @flow_unlikely(i1 %c, i64 %v) {
  br i1 %c, label %t, label %f, !prof !11
t:
  ret i64 %v
f:
  ret i64 0
}
!10 = !{!"branch_weights", i32 2000, i32 1}
!11 = !{!"branch_weights", i32 1, i32 2000}
"""
    assert p1.audit_ir_abi_and_div(good_ir, gates)[0] == []
    bw_v, weights = p1.audit_ir_branch_weights(good_ir, ["flow_likely", "flow_unlikely"])
    assert bw_v == [] and weights == {"flow_likely": [2000, 1], "flow_unlikely": [1, 2000]}

    bad_ir = good_ir.replace(
        "define { i64, i64 } @register_pair(i64 %0, i64 %1)",
        "define void @register_pair(ptr sret([32 x i8]) %out, ptr byval([32 x i8]) %p)",
    ).replace(
        "%r = mul i64 %n, 3",
        "%r = udiv i64 %n, 3",
    ).replace(
        '!10 = !{!"branch_weights", i32 2000, i32 1}',
        '!10 = !{!"branch_weights", i32 1, i32 2000}',
    )
    ir_v, _ = p1.audit_ir_abi_and_div(bad_ir, gates)
    assert any("register_pair" in v for v in ir_v)
    assert any("fast_divisor_u64_div_branchless" in v and "unreduced" in v for v in ir_v)
    bad_bw, _ = p1.audit_ir_branch_weights(bad_ir, ["flow_likely", "flow_unlikely"])
    assert any("flow_likely" in v and "w0 > w1" in v for v in bad_bw)


def test_mca_region_throughput_aarch64_and_ffi_compare():
    asm = "foo:\n\taddq $1, %rax\n\tretq\n.Lfunc_end0:\n"
    assert "addq $1, %rax" in p1.extract_mca_region(asm, "foo")
    assert p1.parse_mca_throughput("Iterations: 100\nBlock RThroughput: 0.75\n") == 0.75
    with pytest.raises(ValueError):
        p1.parse_mca_throughput("Iterations: 100\n")

    shapes = [
        "RegisterPair", "RegisterSmall", "RegisterCAbi",
        "FloatPair", "OverAlignedFloat", "FastDivisorU32",
    ]
    aarch64_ir = """
define [2 x i64] @abi_register_pair([2 x i64] %0) { ret [2 x i64] %0 }
define i64 @abi_register_small(i64 %0) { ret i64 %0 }
define [2 x i64] @abi_register_c_abi([2 x i64] %0) { ret [2 x i64] %0 }
define [2 x double] @abi_float_pair([2 x double] %0) { ret [2 x double] %0 }
define [2 x double] @abi_over_aligned_float([2 x double] %0) { ret [2 x double] %0 }
define void @abi_over_aligned_float_rust(ptr sret([16 x i8]) align 16 %0, ptr align 16 %1) { ret void }
define noundef i32 @abi_fast_divisor_u32([2 x i64] %0, i32 %n) { ret i32 %n }
"""
    assert p1.audit_aarch64_ir(aarch64_ir, shapes)[0] == []
    bad_a64 = aarch64_ir.replace(
        "define [2 x double] @abi_float_pair([2 x double] %0)",
        "define void @abi_float_pair(ptr sret([16 x i8]) %0)",
    )
    assert any("FloatPair" in v for v in p1.audit_aarch64_ir(bad_a64, shapes)[0])

    types = ["CacheAlignedU64", "IsolatedU64", "FastDivisorU64", "BitWordU64"]
    report = {
        "layouts": {
            "CacheAlignedU64": {"size": 64, "align": 64, "value_offset": 0},
            "IsolatedU64": {"size": 128, "align": 128, "value_offset": 0},
            "FastDivisorU64": {"size": 24, "align": 8, "value_offset": 0},
            "BitWordU64": {"size": 8, "align": 8, "value_offset": 0},
        },
        "divisor_samples": [{"divisor": 7, "words": [7, 123, 456], "is_power_of_two": False}],
        "bitword_probe_raw": 42,
    }
    assert p1.compare_ffi_layouts(report, report, types)[0] == 0
    drifted = json.loads(json.dumps(report))
    drifted["divisor_samples"][0]["words"][1] = 999
    drifted["layouts"]["IsolatedU64"]["align"] = 64
    count, details = p1.compare_ffi_layouts(report, drifted, types)
    assert count == 2 and any("IsolatedU64" in d for d in details) and any("divisor 7" in d for d in details)


# Pillar 2: nostd symbol purity, trybuild output parser, hygiene source auditor


def test_audit_nostd_symbols_catches_std_alloc_and_hot_panics():
    clean_def = "0000000000000000 T nostd_fast_div_u64\n0000000000000010 T nostd_bitword_step\n"
    clean_res = p2.audit_nostd_symbols(clean_def, "", ["                 U _RNvNtCs123_4core3fmt5write\n"])
    assert clean_res["std_symbols"] == 0
    assert clean_res["alloc_symbols"] == 0
    assert clean_res["hot_panic_symbols"] == 0
    assert clean_res["exported_hot_symbols"] == ["nostd_bitword_step", "nostd_fast_div_u64"]

    dirty_undef = "\n".join([
        "                 U _ZN3std2io5stdio6_printE",
        "                 U __rust_alloc",
        "                 U _RNvNtCs123_4core9panicking18panic_bounds_check",
    ])
    dirty_res = p2.audit_nostd_symbols(clean_def, dirty_undef)
    assert dirty_res["std_symbols"] == 1
    assert dirty_res["alloc_symbols"] == 1
    assert dirty_res["hot_panic_symbols"] == 1


def test_parse_trybuild_output_tracks_pass_fail_and_unexpected():
    sample = "\n".join([
        "test tests/ui/pass/cache_line.rs [should pass] ... ok",
        "test tests/ui/pass/hygiene.rs ... ok",
        "test tests/ui/fail/cache_line_underfill.rs [should fail to compile] ... ok",
        "test tests/ui/fail/register_pass_large.rs [should fail to compile] ... error",
    ])
    parsed = p2.parse_trybuild_output(sample)
    assert parsed["executed_pass"] == 2
    assert parsed["executed_fail"] == 1
    assert len(parsed["unexpected"]) == 1 and "register_pass_large.rs" in parsed["unexpected"][0]


def test_audit_hygiene_source_on_real_and_broken_consumer():
    macros = ledger.check_specs()["compile_contract"]["parameters"]["hygiene_macros"]
    real_src = (ledger.ROOT / "consumers/hygiene_check/src/lib.rs").read_text(encoding="utf-8")
    ok = p2.audit_hygiene_source(real_src, macros)
    assert ok["macros_found"] == 9 and ok["shadowed_items"] >= 3 and ok["problems"] == []

    bad = p2.audit_hygiene_source("use uarch::prelude::*;\npub struct Result;\n", macros)
    assert any("prelude" in p for p in bad["problems"])
    assert any("missing explicit macro" in p for p in bad["problems"])
