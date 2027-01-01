"""Pillar 1 qualification suite: ABI, codegen, LLVM IR, LLVM-MCA, and C++ FFI layout parity."""
import json
import re
import subprocess
import sys
from pathlib import Path

import ledger
import prepare_host

SUITE = "abi_codegen_matrix"
_HEX = frozenset("0123456789abcdefABCDEF")
_PREFIXES = frozenset(
    "rep repe repz repne repnz lock bnd notrack data16 addr16 addr32 cs ds ss es fs gs rex rex.W rex64".split()
)
_DIV_OPS = frozenset("div udiv sdiv divb divw divl divq idiv idivb idivw idivl idivq".split())
_IDIV_OPS = frozenset("idiv idivb idivw idivl idivq sdiv".split())
_IMUL_OPS = frozenset("imul imulb imulw imull imulq mul mulb mulw mull mulq mulx mulxq mulxl umulh madd msub".split())
_STACK_OPS = frozenset("push pushq pushl pushw pushf pushfq pop popq popl popw popf popfq".split())
_MEM_PREFIX = ("sret", "byval", "dereferenceable")
_MEM_EXACT = frozenset({"sret", "byval", "ptr", "dereferenceable", "dead_on_return"})
_UNWIND_MARKERS = (".gcc_except_table", "_Unwind_Resume", "rust_eh_personality", "__cxa_throw")
_IR_DIV = frozenset({"udiv", "sdiv", "urem", "srem"})


def parse_gates_rs(text, target_arch="x86_64"):
    """Parse Gate records from crates/uarch-probes/src/gate.rs for one target_arch."""
    start = text.find("pub const GATES:")
    if start < 0:
        raise ValueError("GATES constant not found in gate.rs")
    body, gates, pos = text[start:], [], 0
    while (idx := body.find("Gate {", pos)) >= 0:
        depth, end = 0, idx + 5
        while end < len(body):
            depth += (body[end] == "{") - (body[end] == "}")
            end += 1
            if depth == 0:
                break
        block, pos = body[idx:end], end
        arch_m = re.search(r'target_arch:\s*"([^"]+)"', block)
        sym_m = re.search(r'symbol:\s*"([^"]+)"', block)
        abi_m = re.search(r"abi:\s*AbiRule::(\w+)", block)
        if not (arch_m and sym_m and abi_m) or arch_m.group(1) != target_arch:
            continue
        deny_m = re.search(r"deny:\s*&\[(.*?)\]", block, re.S)
        req_m = re.search(r"require:\s*&\[(.*?)\]", block, re.S)
        max_m = re.search(r"max_instructions:\s*Some\((\d+)\)", block)
        sec_m = re.search(r'section:\s*Some\("([^"]+)"\)', block)
        mca_m = re.search(
            r'mca:\s*Some\(McaBound\s*\{.*?cpu:\s*"([^"]+)".*?max_block_reciprocal_throughput:\s*([0-9.]+)',
            block, re.S,
        )
        gates.append({
            "symbol": sym_m.group(1),
            "target_arch": target_arch,
            "deny": re.findall(r"Instruction::(\w+)", deny_m.group(1)) if deny_m else [],
            "require": re.findall(r"Instruction::(\w+)", req_m.group(1)) if req_m else [],
            "max_instructions": int(max_m.group(1)) if max_m else None,
            "abi": abi_m.group(1),
            "section": sec_m.group(1) if sec_m else None,
            "mca": {"cpu": mca_m.group(1), "max_rthroughput": float(mca_m.group(2))} if mca_m else None,
        })
    if not gates:
        raise ValueError(f"no gates parsed for {target_arch}")
    return gates


def _iter_cargo_json(json_lines):
    for raw in json_lines.splitlines():
        line = raw.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def parse_cargo_emitted(json_lines, manifest_path, target_name, extensions=("o", "ll", "s")):
    """Resolve emitted artifact sidecars from cargo --message-format=json output."""
    manifest, selected = str(Path(manifest_path).resolve()), None
    for msg in _iter_cargo_json(json_lines):
        if msg.get("reason") == "build-finished" and msg.get("success") is False:
            raise RuntimeError("cargo build reported success=false")
        if (
            msg.get("reason") == "compiler-artifact"
            and msg.get("manifest_path")
            and str(Path(msg["manifest_path"]).resolve()) == manifest
            and (msg.get("target") or {}).get("name") == target_name
        ):
            selected = [Path(p) for p in msg.get("filenames", [])]
    if not selected:
        raise RuntimeError(f"missing compiler-artifact for {target_name}")
    out = {}
    for ext in extensions:
        hits = [p for p in selected if p.suffix == f".{ext}" and p.is_file()]
        if not hits:
            for p in selected:
                if p.suffix == ".rlib" and p.stem.startswith("lib"):
                    stem = p.stem[3:]
                    cand = p.with_name(f"{stem}.{ext}")
                    if cand.is_file():
                        hits.append(cand)
                    elif (p.parent / "deps").is_dir():
                        hits.extend(q for q in (p.parent / "deps").glob(f"{stem}-*.{ext}") if q.is_file())
        unique = sorted(set(hits))
        if len(unique) != 1:
            raise RuntimeError(f"expected one emitted .{ext} for {target_name}, found {unique}")
        out[ext] = unique[0]
    rlibs = [p for p in selected if p.suffix == ".rlib" and p.is_file()]
    if rlibs:
        out["rlib"] = rlibs[0]
    return out


def parse_cargo_deps_from_json(json_lines, crate_name):
    """Extract exact --extern and -L dependency flags from a single cargo JSON stream."""
    rlib, rmeta, dep_dirs = None, None, set()
    for msg in _iter_cargo_json(json_lines):
        if msg.get("reason") != "compiler-artifact":
            continue
        tname = (msg.get("target") or {}).get("name")
        for filename in msg.get("filenames", []):
            path = Path(filename)
            if path.suffix in (".rlib", ".rmeta", ".so") and path.is_file():
                dep_dirs.add(path.parent)
                if tname == crate_name and path.suffix == ".rlib":
                    rlib = path
                elif tname == crate_name and path.suffix == ".rmeta":
                    rmeta = path
    if rlib is None:
        raise RuntimeError(f"missing compiled {crate_name} rlib in cargo JSON output")
    args = ["--extern", f"{crate_name}={rlib}"]
    if rmeta is not None:
        args += ["--extern", f"{crate_name}={rmeta}"]
    for dep in sorted(dep_dirs):
        args += ["-L", f"dependency={dep}"]
    return args


def _symbol_header(line):
    s = line.strip()
    if " <" not in s or not s.endswith(">:"):
        return None
    addr, _, rest = s.partition(" <")
    return rest[:-2] if addr and all(ch in _HEX for ch in addr) else None


def extract_objdump_symbols(dump_text):
    """Parse llvm-objdump --disassemble --no-show-raw-insn --reloc into per-symbol bodies."""
    bodies, counts, current = {}, {}, None
    for line in dump_text.splitlines():
        if (name := _symbol_header(line)) is not None:
            counts[name] = counts.get(name, 0) + 1
            current = name
            bodies.setdefault(name, [])
            continue
        if current is None or ":" not in line:
            continue
        addr_s, _, rest = line.strip().partition(":")
        insn = rest.strip()
        if not addr_s or not insn or not all(ch in _HEX for ch in addr_s):
            continue
        if insn.startswith("R_"):
            if bodies[current]:
                prev_a, prev_i = bodies[current][-1]
                bodies[current][-1] = (prev_a, f"{prev_i} ; {insn}")
        else:
            bodies[current].append((int(addr_s, 16), insn))
    return bodies, counts


def _mnemonic(insn):
    return next((w for w in insn.split() if w not in _PREFIXES), "")


def _is_tail_jump(insn, symbol, local_addrs):
    if "R_" in insn:
        return True
    words = insn.split()
    operand = next(
        (words[i + 1] if i + 1 < len(words) else "" for i, w in enumerate(words) if w.startswith("jmp") or w in ("b", "br")),
        "",
    )
    if "<" in insn:
        target = insn.split("<", 1)[1].split(">", 1)[0]
        return target != symbol and not target.startswith(f"{symbol}+0x")
    if operand.startswith(".L") or (operand[:-1].isdigit() and operand[-1:] in ("f", "b")):
        return False
    try:
        return int(operand[2:] if operand.startswith("0x") else operand, 16) not in local_addrs
    except ValueError:
        return True


def match_instruction(insn, rule, symbol, local_addrs):
    """Match an objdump instruction line against a Gate Instruction or budget token."""
    op, key = _mnemonic(insn).lower(), rule.lower()
    if key == "jcc":
        return (op.startswith("j") and not op.startswith("jmp")) or op.startswith(("loop", "b.")) or op in ("cbz", "cbnz", "tbz", "tbnz")
    if key == "movabs":
        return op.startswith("movabs")
    if key == "call":
        return op.startswith("call") or op in ("bl", "blr") or ((op.startswith("jmp") or op in ("b", "br")) and _is_tail_jump(insn, symbol, local_addrs))
    if key == "div":
        return op in _DIV_OPS
    if key == "idiv":
        return op in _IDIV_OPS
    if key == "imul":
        return op in _IMUL_OPS
    if key == "udivti3":
        return "__udivti3" in insn
    if key in ("pext", "pdep"):
        return op.startswith(key)
    if key == "setb":
        return op in ("setb", "setc", "setnae")
    if key == "test":
        return op in ("test", "testb", "testw", "testl", "testq")
    return op == key


def audit_asm_gates(dump_text, gates, extra_budgets=None):
    """Audit objdump disassembly against all Gate rules and explicit codegen budgets."""
    bodies, counts = extract_objdump_symbols(dump_text)
    violations, stats, extra_budgets = [], {}, extra_budgets or {}
    for gate in gates:
        sym, body = gate["symbol"], bodies.get(gate["symbol"], [])
        if counts.get(sym, 0) != 1 or not body:
            violations.append(f"{sym}: expected unique non-empty disassembly")
            continue
        local_addrs, insns = {a for a, _ in body}, [t for _, t in body]
        stats[sym] = len(insns)
        if gate["abi"] == "Registers":
            for insn in insns:
                compact = insn.lower().replace(" ", "")
                if _mnemonic(insn).lower() in _STACK_OPS or any(p in compact for p in ("(%rsp", "(%rbp", "[rsp", "[rbp", "[sp")):
                    violations.append(f"{sym}: register leaf uses stack frame or spill: {insn}")
                    break
        budget = extra_budgets.get(sym, {})
        max_insns = gate["max_instructions"]
        if "max_instructions" in budget:
            max_insns = budget["max_instructions"] if max_insns is None else min(max_insns, budget["max_instructions"])
        if max_insns is not None and len(insns) > max_insns:
            violations.append(f"{sym}: {len(insns)} instructions exceeds limit {max_insns}")
        denied = list(gate["deny"]) + [r for r in budget.get("forbidden", []) if r not in gate["deny"]]
        for rule in denied:
            hit = next((i for i in insns if match_instruction(i, rule, sym, local_addrs)), None)
            if hit is not None:
                violations.append(f"{sym}: forbidden {rule} in '{hit}'")
        for rule in gate["require"]:
            if not any(match_instruction(i, rule, sym, local_addrs) for i in insns):
                violations.append(f"{sym}: missing required {rule}")
    return violations, stats


def audit_nm_symbols(nm_text, gates):
    """Validate unique non-zero defined text symbol sizes from POSIX llvm-nm output."""
    rows_by_sym = {}
    for line in nm_text.splitlines():
        fields = line.split()
        if fields:
            rows_by_sym.setdefault(fields[0], []).append(fields)
    violations, sizes = [], {}
    for gate in gates:
        sym, rows = gate["symbol"], rows_by_sym.get(gate["symbol"], [])
        if len(rows) != 1:
            violations.append(f"{sym}: expected 1 nm symbol, got {len(rows)}")
            continue
        row = rows[0]
        if len(row) != 4 or row[1] not in ("T", "t"):
            violations.append(f"{sym}: invalid nm record {row}")
            continue
        try:
            int(row[2], 16)
            size = int(row[3], 16)
        except ValueError:
            violations.append(f"{sym}: non-hex nm address/size {row}")
            continue
        if size <= 0:
            violations.append(f"{sym}: zero nm symbol size")
            continue
        sizes[sym] = size
    return violations, sizes


def _is_rodata_reloc(line):
    words = line.split()
    for i, word in enumerate(words):
        if word.startswith("R_"):
            target = (words[i + 1] if i + 1 < len(words) else "").split("+")[0].split("-")[0]
            return (
                "GOT" not in word and "PLT" not in word
                and word not in ("R_AARCH64_CALL26", "R_AARCH64_JUMP26")
                and (target == ".rodata" or target.startswith(".rodata."))
            )
    return False


def audit_readobj_report(readobj_text, gates):
    """Validate ELF sections, cold placement, zero unwind artifacts, and hot-leaf relocations."""
    if "Sections [" not in readobj_text or "Relocations [" not in readobj_text:
        return ["readobj omitted Sections or Relocations"]
    violations = [f"unwind artifact found: {m}" for m in _UNWIND_MARKERS if m in readobj_text]
    symbols = {}
    for chunk in readobj_text.split("  Symbol {")[1:]:
        fields = dict(l.strip().split(": ", 1) for l in chunk.split("  }", 1)[0].splitlines() if ": " in l)
        name = fields.get("Name", "").split(" (", 1)[0].strip()
        if name:
            symbols.setdefault(name, []).append(fields)
    relocs, cur_sec = {}, None
    for raw in readobj_text.splitlines():
        line = raw.strip()
        if line.startswith("Section (") and line.endswith("{"):
            m = re.search(r"\.rela?(\S+)\s*\{$", line)
            cur_sec = m.group(1) if m else None
        elif line == "}":
            cur_sec = None
        elif cur_sec and line.startswith("0x"):
            relocs.setdefault(cur_sec, []).append(line)
    for gate in gates:
        sym, recs = gate["symbol"], symbols.get(gate["symbol"], [])
        if len(recs) != 1:
            violations.append(f"{sym}: missing unique readobj symbol")
            continue
        rec = recs[0]
        sec = rec.get("Section", "").split(" (", 1)[0].strip()
        if gate["section"] and sec != gate["section"] and not sec.startswith(f"{gate['section']}."):
            violations.append(f"{sym}: section {sec!r} outside {gate['section']!r}")
        try:
            start, size = int(rec.get("Value", ""), 16), int(rec.get("Size", "0"), 10)
        except ValueError:
            violations.append(f"{sym}: invalid readobj value/size")
            continue
        if size <= 0:
            violations.append(f"{sym}: zero readobj size")
            continue
        if gate["section"] is None and ("Call" in gate["deny"] or gate["abi"] == "Registers"):
            for rline in relocs.get(sec, []):
                off = int(rline.split()[0], 16)
                if start <= off < start + size and not _is_rodata_reloc(rline):
                    violations.append(f"{sym}: unexpected hot leaf relocation: {rline}")
                    break
    return violations


def audit_size_report(sysv_text, max_text_bytes=32768):
    """Verify non-zero .text footprint within L1I budget from llvm-size --format=sysv."""
    total = 0
    for line in sysv_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and (parts[0] == ".text" or parts[0].startswith(".text.")):
            try:
                total += int(parts[1])
            except ValueError:
                return [f"invalid llvm-size row: {line}"], 0
    if total <= 0:
        return ["missing non-zero .text footprint"], total
    if total > max_text_bytes:
        return [f".text footprint {total} exceeds {max_text_bytes}"], total
    return [], total


def _ir_symbol_name(signature):
    if "@" not in signature:
        return None
    after = signature.split("@", 1)[1]
    return after[1:].split('"', 1)[0] if after.startswith('"') else after.split("(", 1)[0].strip()


def _find_body_brace(header):
    """Locate the function-body opening '{' after @name(...) in an LLVM IR define line."""
    at = header.find("@")
    if at < 0:
        return -1
    lparen = header.find("(", at)
    if lparen < 0:
        return -1
    depth, pos = 0, lparen
    while pos < len(header):
        ch = header[pos]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return header.find("{", pos + 1)
        pos += 1
    return -1


def parse_ir_definitions(ir_text):
    """Parse LLVM IR `define` headers and bodies (both single-line and multi-line)."""
    defs, lines, i = {}, ir_text.splitlines(), 0
    while i < len(lines):
        if not lines[i].lstrip().startswith("define "):
            i += 1
            continue
        header, i = lines[i].strip(), i + 1
        while (brace := _find_body_brace(header)) < 0 and i < len(lines):
            header, i = f"{header} {lines[i].strip()}", i + 1
        if brace < 0:
            break
        sig, tail = f"{header[:brace].rstrip()} {{", header[brace + 1:]
        if "}" in tail:
            body = [tail.rsplit("}", 1)[0].strip()]
        else:
            body = [tail] if tail.strip() else []
            while i < len(lines) and lines[i].strip() != "}":
                body.append(lines[i])
                i += 1
            i += 1
        if name := _ir_symbol_name(sig):
            defs.setdefault(name, []).append((sig, body))
    return defs


def _ir_tokens(signature):
    return [tok for tok in re.split(r"[\s,()]+", signature) if tok]


def _has_memory_abi(signature):
    return any(t in _MEM_EXACT or any(t.startswith(f"{p}(") for p in _MEM_PREFIX) for t in _ir_tokens(signature))


def audit_ir_abi_and_div(ir_text, gates):
    """Check LLVM IR register-passing ABI contracts, memory controls, and eliminated division."""
    defs, violations, abi_checked = parse_ir_definitions(ir_text), [], {}
    for gate in gates:
        sym, entries = gate["symbol"], defs.get(gate["symbol"], [])
        if len(entries) != 1:
            violations.append(f"{sym}: expected 1 LLVM IR definition, found {len(entries)}")
            continue
        header, body = entries[0]
        if gate["abi"] == "Registers":
            if _has_memory_abi(header):
                violations.append(f"{sym}: indirect value-passing memory fallback in IR")
            abi_checked[sym] = "Registers"
        elif gate["abi"] == "MemoryControl":
            if not any(t == "byval" or t.startswith("byval(") for t in _ir_tokens(header)):
                violations.append(f"{sym}: memory control lacks byval in IR")
            abi_checked[sym] = "MemoryControl"
        if sym.startswith("fast_divisor_"):
            for line in body:
                code = line.split(";", 1)[0]
                if any(tok in _IR_DIV for tok in code.split()):
                    violations.append(f"{sym}: unreduced integer division in IR: {code.strip()}")
                    break
    return violations, abi_checked


def audit_ir_branch_weights(ir_text, probes):
    """Verify LLVM IR !prof branch_weights metadata direction for likely/unlikely probes."""
    defs = parse_ir_definitions(ir_text)
    meta = {m.group(1): m.group(2) for l in ir_text.splitlines() if (m := re.match(r"^!(\d+)\s*=\s*(.*)$", l.strip()))}
    violations, weights = [], {}
    for sym in probes:
        entries = defs.get(sym, [])
        if len(entries) != 1:
            violations.append(f"{sym}: missing unique IR definition")
            continue
        prof_id = next((m.group(1) for l in entries[0][1] if (m := re.search(r"!prof\s+!(\d+)", l))), None)
        if prof_id is None or prof_id not in meta or '"branch_weights"' not in meta[prof_id]:
            violations.append(f"{sym}: missing !prof branch_weights metadata")
            continue
        nums = [int(x) for x in re.findall(r"i32\s+(\d+)", meta[prof_id])]
        if len(nums) != 2:
            violations.append(f"{sym}: expected 2 branch weights, got {nums}")
            continue
        w0, w1 = nums
        weights[sym] = [w0, w1]
        if sym == "flow_likely" and not (w0 > w1):
            violations.append(f"{sym}: expected w0 > w1, got {w0} <= {w1}")
        elif sym == "flow_unlikely" and not (w0 < w1):
            violations.append(f"{sym}: expected w0 < w1, got {w0} >= {w1}")
    return violations, weights


def extract_mca_region(asm_text, symbol):
    """Extract one function body from compiler assembly for llvm-mca."""
    active, complete, count, out = False, False, 0, []
    for line in asm_text.splitlines():
        text = line.split("#", 1)[0].strip()
        if text in (f"{symbol}:", f'"{symbol}":'):
            count, active = count + 1, True
        elif active and text.startswith((".Lfunc_end", ".size")):
            active, complete = False, True
        elif active and text and (not text.startswith(".") or text.endswith(":")):
            out.append(line)
    if count != 1 or not complete or not out:
        raise ValueError(f"{symbol}: missing or incomplete assembly function")
    return "\n".join(out) + "\n"


def parse_mca_throughput(report_text):
    """Extract finite non-negative Block RThroughput from llvm-mca output."""
    vals = [float(l.split(":", 1)[1].strip()) for l in report_text.splitlines() if l.strip().startswith("Block RThroughput:")]
    if len(vals) != 1 or vals[0] < 0.0:
        raise ValueError(f"expected one valid Block RThroughput, got {vals}")
    return vals[0]


def audit_aarch64_ir(ir_text, shapes):
    """Verify AAPCS64 register lowering and over-aligned semantics for all 6 shapes."""
    defs = parse_ir_definitions(ir_text)
    spec = {
        "RegisterPair": ("abi_register_pair", "[2 x i64]"),
        "RegisterSmall": ("abi_register_small", "i64"),
        "RegisterCAbi": ("abi_register_c_abi", "[2 x i64]"),
        "FloatPair": ("abi_float_pair", "[2 x double]"),
        "OverAlignedFloat": ("abi_over_aligned_float", "[2 x double]"),
        "FastDivisorU32": ("abi_fast_divisor_u32", "[2 x i64]"),
    }
    violations, sigs = [], {}
    for shape in shapes:
        sym, want = spec[shape]
        entries = defs.get(sym, [])
        if len(entries) != 1:
            violations.append(f"{shape}: missing unique IR definition @{sym}")
            continue
        header = entries[0][0]
        sigs[shape] = header
        if _has_memory_abi(header):
            violations.append(f"{shape}: unexpected memory fallback in AAPCS64 IR: {header}")
        if want not in header:
            violations.append(f"{shape}: expected {want!r} in AAPCS64 IR: {header}")
    over_rust = defs.get("abi_over_aligned_float_rust", [])
    if len(over_rust) != 1 or "align 16" not in over_rust[0][0]:
        violations.append("OverAlignedFloat: missing align-16 Rust ABI control signature")
    else:
        sigs["OverAlignedFloat_rust_control"] = over_rust[0][0]
    return violations, sigs


def compare_ffi_layouts(rust_report, cpp_report, expected_types):
    """Compare Rust and C++26 FFI type layouts, BitWord raw value, and FastDivisorU64 words."""
    mismatches = []
    r_lay, c_lay = rust_report.get("layouts", {}), cpp_report.get("layouts", {})
    for name in expected_types:
        if r_lay.get(name) != c_lay.get(name):
            mismatches.append(f"layout {name}: rust={r_lay.get(name)} cpp={c_lay.get(name)}")
    if rust_report.get("bitword_probe_raw") != cpp_report.get("bitword_probe_raw"):
        mismatches.append(f"bitword_probe_raw: rust={rust_report.get('bitword_probe_raw')} cpp={cpp_report.get('bitword_probe_raw')}")
    r_divs, c_divs = rust_report.get("divisor_samples", []), cpp_report.get("divisor_samples", [])
    if len(r_divs) != len(c_divs) or not r_divs:
        mismatches.append(f"divisor count mismatch: rust={len(r_divs)} cpp={len(c_divs)}")
    else:
        for rs, cs in zip(r_divs, c_divs):
            if rs != cs:
                mismatches.append(f"divisor {rs.get('divisor')}: rust={rs} cpp={cs}")
    return len(mismatches), mismatches


def _run_cmd(argv, cwd=None, env=None, check=True):
    done = subprocess.run([str(x) for x in argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", check=False)
    if check and done.returncode != 0:
        raise RuntimeError(f"command failed ({done.returncode}): {' '.join(map(str, argv))}\n{done.stderr[-1200:] or done.stdout[-1200:]}")
    return done

def _compile_probes(toolchain, cpu, target_subdir):
    target_dir = ledger.ROOT / "target" / target_subdir
    env = ledger.build_env(target_dir, {"CARGO_PROFILE_RELEASE_LTO": "off", "CARGO_ENCODED_RUSTFLAGS": f"-Ctarget-cpu={cpu}"})
    done = _run_cmd(["cargo", f"+{toolchain}", "rustc", "--manifest-path", ledger.REPOSITORY / "Cargo.toml", "--locked", "-p", "uarch-probes", "--release", "--lib", "--message-format=json", "--target", "x86_64-unknown-linux-gnu", "--target-dir", target_dir, "--", "--emit=llvm-ir,asm,obj,link"], cwd=ledger.REPOSITORY, env=env)
    return parse_cargo_emitted(done.stdout, ledger.REPOSITORY / "crates/uarch-probes/Cargo.toml", "uarch_probes")

def _llvm_tools():
    return {n: prepare_host.find_tool(n, r"LLVM version 23\.")[0] for n in ("llvm-objdump", "llvm-nm", "llvm-readobj", "llvm-size", "llvm-mca")}

def _audit_probe_artifact(artifacts, gates, tools, branch_probes, extra_budgets=None, check_ir=True):
    dump = _run_cmd([tools["llvm-objdump"], "--disassemble", "--no-show-raw-insn", "--reloc", artifacts["o"]]).stdout
    nm_out = _run_cmd([tools["llvm-nm"], "-S", "--defined-only", "--print-size", "--size-sort", "--format=posix", artifacts["o"]]).stdout
    ro_out = _run_cmd([tools["llvm-readobj"], "--sections", "--symbols", "--relocations", artifacts["o"]]).stdout
    sz_out = _run_cmd([tools["llvm-size"], "--format=sysv", artifacts["o"]]).stdout
    asm_v, _ = audit_asm_gates(dump, gates, extra_budgets=extra_budgets)
    nm_v, sizes = audit_nm_symbols(nm_out, gates)
    ro_v = audit_readobj_report(ro_out, gates)
    sz_v, text_bytes = audit_size_report(sz_out)
    ir_v, abi_map, bw_v, bw_map = [], {}, [], {}
    if check_ir:
        ir_text = artifacts["ll"].read_text(encoding="utf-8")
        ir_v, abi_map = audit_ir_abi_and_div(ir_text, gates)
        bw_v, bw_map = audit_ir_branch_weights(ir_text, branch_probes)
    return {
        "violations": asm_v + nm_v + ro_v + sz_v + ir_v + bw_v, "probes_audited": len(sizes), "text_bytes": text_bytes, "branch_weights": bw_map,
        "fingerprint": {"abi_map": abi_map, "cold_symbols": sorted(g["symbol"] for g in gates if g["section"]), "branch_directions": {k: (v[0] > v[1]) for k, v in bw_map.items()}, "asm_clean": not asm_v, "ir_clean": not ir_v, "readobj_clean": not ro_v},
    }

def case_nightly_5cpu(ctx):
    gates = parse_gates_rs((ledger.REPOSITORY / "crates/uarch-probes/src/gate.rs").read_text(encoding="utf-8"))
    tools, x86_cpus, mca_cpus = _llvm_tools(), ctx.parameters["x86_cpus"], ctx.parameters["mca_cpus"]
    branch_probes, budgets = ctx.parameters["branch_weight_probes"], ctx.parameters["codegen_budgets"]
    per_cpu, all_violations, x86_64_art, bw_counts = {}, [], None, []
    for cpu in x86_cpus:
        art = _compile_probes("nightly", cpu, "abi-nightly")
        if cpu == "x86-64":
            x86_64_art = art
        audit = _audit_probe_artifact(art, gates, tools, branch_probes, budgets, True)
        per_cpu[cpu] = {"probes": audit["probes_audited"], "text_bytes": audit["text_bytes"], "violations": len(audit["violations"])}
        all_violations.extend(f"{cpu}: {v}" for v in audit["violations"])
        bw_counts.append(len(audit["branch_weights"]))
    bw_checked = min(bw_counts) if bw_counts else 0
    asm_text, mca_dir = x86_64_art["s"].read_text(encoding="utf-8"), ctx.out_dir / "mca"
    mca_dir.mkdir(parents=True, exist_ok=True)
    budget_violations, mca_results = [], {}
    for sym, spec in budgets.items():
        mca_in = mca_dir / f"{sym}.mca.s"
        mca_in.write_text(f"# LLVM-MCA-BEGIN {sym}\n{extract_mca_region(asm_text, sym)}# LLVM-MCA-END {sym}\n", encoding="utf-8")
        mca_results[sym], limits = {}, spec.get("max_rthroughput", {})
        for mca_cpu in mca_cpus:
            rthru = parse_mca_throughput(_run_cmd([tools["llvm-mca"], "--bottleneck-analysis", f"-mcpu={mca_cpu}", mca_in]).stdout)
            mca_results[sym][mca_cpu] = rthru
            if mca_cpu in limits and rthru > limits[mca_cpu]:
                budget_violations.append(f"{sym}/{mca_cpu}: {rthru} > {limits[mca_cpu]}")
    return {
        "cpus": len(x86_cpus), "probes_per_cpu": min(v["probes"] for v in per_cpu.values()), "contract_violations": len(all_violations),
        "branch_weights_checked": bw_checked, "mca_cpus": len(mca_cpus), "budgeted_probes": len(budgets),
        "budget_violations": len(budget_violations), "per_cpu": per_cpu, "mca_results": mca_results,
        "violation_samples": (all_violations + budget_violations)[:10],
    }

def case_msrv_parity(ctx):
    gates = parse_gates_rs((ledger.REPOSITORY / "crates/uarch-probes/src/gate.rs").read_text(encoding="utf-8"))
    tools, branch_probes, budgets = _llvm_tools(), ctx.parameters["branch_weight_probes"], ctx.parameters["codegen_budgets"]
    n_aud = _audit_probe_artifact(_compile_probes("nightly", "x86-64", "abi-nightly"), gates, tools, branch_probes, budgets, True)
    m_aud = _audit_probe_artifact(_compile_probes("1.95.0", "x86-64", "abi-msrv"), gates, tools, branch_probes, budgets, True)
    mismatches = [f"{k}: nightly={n_aud['fingerprint'][k]} msrv={m_aud['fingerprint'][k]}" for k in n_aud["fingerprint"] if n_aud["fingerprint"][k] != m_aud["fingerprint"][k]]
    return {
        "probes_checked": m_aud["probes_audited"], "contract_violations": len(m_aud["violations"]),
        "mismatches": len(mismatches), "msrv_branch_weights": m_aud["branch_weights"],
        "text_bytes": m_aud["text_bytes"], "violation_samples": (m_aud["violations"] + mismatches)[:10],
    }

_AARCH64_PROBE_SRC = """#![no_std]
#[uarch::register_pass] #[derive(Clone, Copy)] pub struct RegisterPair { pub lo: u64, pub hi: u64 }
#[uarch::register_pass] #[derive(Clone, Copy)] pub struct RegisterSmall { pub a: u16, pub b: u16, pub c: u16, pub d: u16 }
#[uarch::register_pass(c_abi)] #[derive(Clone, Copy)] pub struct RegisterCAbi { pub words: [u32; 3] }
#[uarch::register_pass] #[derive(Clone, Copy)] pub struct FloatPair { pub x: f64, pub y: f64 }
#[repr(C, align(16))] #[derive(Clone, Copy)] pub struct OverAlignedFloat { pub x: f64, pub y: f64 }
#[unsafe(no_mangle)] #[inline(never)] pub extern "C" fn abi_register_pair(v: RegisterPair) -> RegisterPair { RegisterPair { lo: v.lo.wrapping_add(1), hi: v.hi.wrapping_add(2) } }
#[unsafe(no_mangle)] #[inline(never)] pub extern "C" fn abi_register_small(v: RegisterSmall) -> RegisterSmall { RegisterSmall { a: v.a.wrapping_add(1), b: v.b.wrapping_add(2), c: v.c.wrapping_add(3), d: v.d.wrapping_add(4) } }
#[unsafe(no_mangle)] #[inline(never)] pub extern "C" fn abi_register_c_abi(v: RegisterCAbi) -> RegisterCAbi { RegisterCAbi { words: [v.words[0].wrapping_add(1), v.words[1].wrapping_add(2), v.words[2].wrapping_add(3)] } }
#[unsafe(no_mangle)] #[inline(never)] pub extern "C" fn abi_float_pair(v: FloatPair) -> FloatPair { FloatPair { x: v.x + 1.0, y: v.y + 2.0 } }
#[unsafe(no_mangle)] #[inline(never)] pub extern "C" fn abi_over_aligned_float(v: OverAlignedFloat) -> OverAlignedFloat { OverAlignedFloat { x: v.x + 3.0, y: v.y + 4.0 } }
#[unsafe(no_mangle)] #[inline(never)] pub fn abi_over_aligned_float_rust(v: OverAlignedFloat) -> OverAlignedFloat { OverAlignedFloat { x: v.x + 5.0, y: v.y + 6.0 } }
#[unsafe(no_mangle)] #[inline(never)] pub extern "C" fn abi_fast_divisor_u32(d: uarch::arithmetic::FastDivisorU32, n: u32) -> u32 { d.rem(n) }
"""

def case_aarch64_abi_ir(ctx):
    shapes, target_dir = ctx.parameters["aarch64_shapes"], ledger.ROOT / "target/aarch64-abi"
    env = ledger.build_env(target_dir)
    done = _run_cmd(["cargo", "+nightly", "build", "--manifest-path", ledger.REPOSITORY / "Cargo.toml", "--locked", "-p", "uarch", "--no-default-features", "--release", "--lib", "--message-format=json", "--target", "aarch64-unknown-linux-gnu", "--target-dir", target_dir], cwd=ledger.REPOSITORY, env=env)
    work = ctx.out_dir / "aarch64_abi"
    work.mkdir(parents=True, exist_ok=True)
    src, ir_out = work / "probe.rs", work / "probe.ll"
    src.write_text(_AARCH64_PROBE_SRC, encoding="utf-8")
    ext = parse_cargo_deps_from_json(done.stdout, "uarch")
    _run_cmd(["rustc", "+nightly", "--edition=2024", "-O", "--crate-type=lib", "--target", "aarch64-unknown-linux-gnu", "--emit=llvm-ir", "-o", ir_out, *ext, src], env=env)
    violations, sigs = audit_aarch64_ir(ir_out.read_text(encoding="utf-8"), shapes)
    return {"shapes": len(shapes), "mismatches": len(violations), "signatures": sigs, "violation_samples": violations[:10]}

_CPP_LAYOUT_SRC = r"""#include <array>
#include <bit>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <limits>
#include <uarch/core/arithmetic/fast_divisor_u64.hpp>
#include <uarch/core/bits/bit_word.hpp>
#include <uarch/core/layout/cache_aligned.hpp>
#include <uarch/core/layout/isolated.hpp>
struct BitWordSpec { using Word = std::uint64_t; [[= uarch::bits::Flag{0}]] bool ready; [[= uarch::bits::Field{8, 8}]] std::uint8_t kind; [[= uarch::bits::Field{32, 32}]] std::uint32_t seq; };
int main() {
  using CA = uarch::layout::CacheAligned<std::uint64_t>;
  using Iso = uarch::layout::Isolated<std::uint64_t>;
  using FD = uarch::arithmetic::FastDivisorU64;
  using BW = uarch::bits::BitWord<BitWordSpec>;
  constexpr std::array<std::uint64_t, 10> kDivs = {1ULL, 2ULL, 3ULL, 5ULL, 7ULL, 10ULL, 64ULL, 97ULL, 1000ULL, std::numeric_limits<std::uint64_t>::max()};
  auto bw = BW::from_raw(0).with<^^BitWordSpec::kind>(std::uint8_t{0xAB}).with_flags<^^BitWordSpec::ready>()
                .wrapping_add_top_field<^^BitWordSpec::seq>(0xFFFFFFFFULL).wrapping_add_top_field<^^BitWordSpec::seq>(2ULL);
  std::printf("{\"layouts\":{\"CacheAlignedU64\":{\"size\":%zu,\"align\":%zu,\"value_offset\":%zu},"
              "\"IsolatedU64\":{\"size\":%zu,\"align\":%zu,\"value_offset\":%zu},"
              "\"FastDivisorU64\":{\"size\":%zu,\"align\":%zu,\"value_offset\":0},"
              "\"BitWordU64\":{\"size\":%zu,\"align\":%zu,\"value_offset\":0}},\"divisor_samples\":[",
              sizeof(CA), alignof(CA), offsetof(CA, value), sizeof(Iso), alignof(Iso), offsetof(Iso, value),
              sizeof(FD), alignof(FD), sizeof(BW), alignof(BW));
  for (std::size_t i = 0; i < kDivs.size(); ++i) {
    auto res = FD::try_new(kDivs[i]);
    if (!res) return 2;
    auto w = std::bit_cast<std::array<std::uint64_t, 3>>(*res);
    std::printf("{\"divisor\":%llu,\"words\":[%llu,%llu,%llu],\"is_power_of_two\":%s}%s",
                static_cast<unsigned long long>(kDivs[i]), static_cast<unsigned long long>(w[0]),
                static_cast<unsigned long long>(w[1]), static_cast<unsigned long long>(w[2]),
                res->is_power_of_two() ? "true" : "false", (i + 1 < kDivs.size()) ? "," : "");
  }
  std::printf("],\"bitword_probe_raw\":%llu}\n", static_cast<unsigned long long>(bw.raw()));
  return 0;
}
"""

def _clang_runtime_link_flags(clang_bin):
    flags, rpaths = [], []
    for lib in ("libc++.so.1", "libc.so.6"):
        found = _run_cmd([clang_bin, "-stdlib=libc++", f"-print-file-name={lib}"]).stdout.strip()
        if found and Path(found).is_file():
            parent = str(Path(found).resolve().parent)
            if parent not in rpaths:
                rpaths.append(parent)
                flags.append(f"-Wl,-rpath,{parent}")
    loader = _run_cmd([clang_bin, "-print-file-name=ld-linux-x86-64.so.2"]).stdout.strip()
    if loader and Path(loader).is_file():
        flags.append(f"-Wl,--dynamic-linker,{Path(loader).resolve()}")
    return flags

def case_cpp_ffi_layout(ctx):
    expected_types = ctx.parameters["ffi_layout_types"]
    bin_dir = ledger.build_driver("ffi_layout_driver", profile="release", target_subdir="drivers")
    rust_report = json.loads(_run_cmd([bin_dir / "ffi_layout_driver"], env=ledger.clean_env()).stdout)
    clang_bin, _ = prepare_host.find_tool("clang-glibc", r"^clang version 21\.")
    uarch_cpp, ref_commit = prepare_host.find_reference()
    if _run_cmd(["git", "-C", uarch_cpp, "rev-parse", "HEAD"]).stdout.strip() != ref_commit or _run_cmd(["git", "-C", uarch_cpp, "status", "--porcelain"]).stdout.strip():
        raise RuntimeError(f"C++ reference at {uarch_cpp} must be clean and checked out at {ref_commit}")
    work = ctx.out_dir / "cpp_ffi"
    work.mkdir(parents=True, exist_ok=True)
    cpp_src, cpp_bin = work / "layout_inspector.cpp", work / "layout_inspector"
    cpp_src.write_text(_CPP_LAYOUT_SRC, encoding="utf-8")
    _run_cmd([clang_bin, "-std=c++26", "-O2", "-fno-exceptions", "-fno-rtti", "-freflection-latest", "-stdlib=libc++", f"-I{uarch_cpp / 'include'}", cpp_src, "-o", cpp_bin, *_clang_runtime_link_flags(clang_bin)], env=ledger.clean_env())
    cpp_report = json.loads(_run_cmd([cpp_bin], env=ledger.clean_env()).stdout)
    mismatches, details = compare_ffi_layouts(rust_report, cpp_report, expected_types)
    return {
        "types": len(expected_types), "divisor_samples": len(rust_report.get("divisor_samples", [])),
        "mismatches": mismatches, "rust_layouts": rust_report.get("layouts", {}),
        "cpp_layouts": cpp_report.get("layouts", {}), "bitword_probe_raw": rust_report.get("bitword_probe_raw"),
        "mismatch_details": details,
    }

def case_neg_injected_div_or_spill(ctx):
    gates = {g["symbol"]: g for g in parse_gates_rs((ledger.REPOSITORY / "crates/uarch-probes/src/gate.rs").read_text(encoding="utf-8"))}
    tools, base_art = _llvm_tools(), _compile_probes("nightly", "x86-64", "abi-nightly")
    base_dump = _run_cmd([tools["llvm-objdump"], "--disassemble", "--no-show-raw-insn", "--reloc", base_art["o"]]).stdout
    base_gates = [gates["fast_divisor_u64_div_branchless"], gates["register_pair"]]
    baseline_ok = int(not audit_asm_gates(base_dump, base_gates)[0] and not audit_ir_abi_and_div(base_art["ll"].read_text(encoding="utf-8"), base_gates)[0])
    work = ctx.out_dir / "neg_div_spill"
    work.mkdir(parents=True, exist_ok=True)
    mut_src = work / "mutants.rs"
    mut_src.write_text(
        "#![no_std]\n#[repr(C)] #[derive(Clone, Copy)] pub struct BigPair { pub a: u64, pub b: u64, pub c: u64, pub d: u64 }\n"
        "#[unsafe(no_mangle)] #[inline(never)] pub extern \"C\" fn fast_divisor_u64_div_branchless(n: u64, d: u64) -> u64 { n / (d | 1) }\n"
        "#[unsafe(no_mangle)] #[inline(never)] pub extern \"C\" fn register_pair(p: BigPair) -> BigPair { BigPair { a: p.a + 1, b: p.b + 2, c: p.c + 3, d: p.d + 4 } }\n",
        encoding="utf-8",
    )
    _run_cmd(["rustc", "+nightly", "--edition=2024", "-O", "--crate-type=lib", "--target", "x86_64-unknown-linux-gnu", "--emit=obj,llvm-ir", "--out-dir", work, mut_src], env=ledger.clean_env())
    mut_dump = _run_cmd([tools["llvm-objdump"], "--disassemble", "--no-show-raw-insn", "--reloc", work / "mutants.o"]).stdout
    mut_ir = (work / "mutants.ll").read_text(encoding="utf-8")
    div_asm_v, _ = audit_asm_gates(mut_dump, [gates["fast_divisor_u64_div_branchless"]])
    div_ir_v, _ = audit_ir_abi_and_div(mut_ir, [gates["fast_divisor_u64_div_branchless"]])
    spill_ir_v, _ = audit_ir_abi_and_div(mut_ir, [gates["register_pair"]])
    rejected = int(bool(div_asm_v and div_ir_v)) + int(bool(spill_ir_v))
    return {"violation": "codegen_forbidden_opcode_or_spill_caught" if rejected == 2 else "none", "baseline_accepted": baseline_ok, "mutants_rejected": rejected, "caught_diagnostics": (div_asm_v + div_ir_v + spill_ir_v)[:6]}

def case_neg_wrong_branch_weight(ctx):
    probes = ctx.parameters["branch_weight_probes"]
    base_art = _compile_probes("nightly", "x86-64", "abi-nightly")
    baseline_ok = int(not audit_ir_branch_weights(base_art["ll"].read_text(encoding="utf-8"), probes)[0])
    target_dir = ledger.ROOT / "target/abi-nightly"
    env = ledger.build_env(target_dir, {"CARGO_PROFILE_RELEASE_LTO": "off", "CARGO_ENCODED_RUSTFLAGS": "-Ctarget-cpu=x86-64"})
    core_done = _run_cmd(["cargo", "+nightly", "build", "--manifest-path", ledger.REPOSITORY / "Cargo.toml", "--locked", "-p", "uarch-core", "--release", "--lib", "--message-format=json", "--target", "x86_64-unknown-linux-gnu", "--target-dir", target_dir], cwd=ledger.REPOSITORY, env=env)
    ext = parse_cargo_deps_from_json(core_done.stdout, "uarch_core")
    work = ctx.out_dir / "neg_branch_weight"
    work.mkdir(parents=True, exist_ok=True)
    mut_src, mut_ll = work / "wrong_weights.rs", work / "wrong_weights.ll"
    mut_src.write_text(
        "#![no_std]\n#[unsafe(no_mangle)] #[inline(never)] pub fn flow_likely(c: bool, v: u64) -> u64 {\n"
        "    if uarch_core::flow::unlikely(c) { core::hint::black_box(v).wrapping_add(1) } else { core::hint::black_box(v.wrapping_mul(7)) }\n}\n"
        "#[unsafe(no_mangle)] #[inline(never)] pub fn flow_unlikely(c: bool, v: u64) -> u64 {\n"
        "    if uarch_core::flow::likely(c) { core::hint::black_box(v).wrapping_add(1) } else { core::hint::black_box(v.wrapping_mul(11)) }\n}\n",
        encoding="utf-8",
    )
    _run_cmd(["rustc", "+nightly", "--edition=2024", "-O", "--crate-type=lib", "--target", "x86_64-unknown-linux-gnu", "--emit=llvm-ir", "-o", mut_ll, *ext, mut_src], env=ledger.clean_env())
    mut_v, mut_w = audit_ir_branch_weights(mut_ll.read_text(encoding="utf-8"), probes)
    return {"violation": "ir_branch_weight_direction_caught" if len(mut_v) == len(probes) else "none", "baseline_accepted": baseline_ok, "mutants_rejected": len(mut_v), "mutated_weights": mut_w, "caught_diagnostics": mut_v}

FUNCTIONS = {
    f"{SUITE}.nightly_5cpu_asm_ir_mca": case_nightly_5cpu,
    f"{SUITE}.msrv_codegen_parity": case_msrv_parity,
    f"{SUITE}.aarch64_abi_ir": case_aarch64_abi_ir,
    f"{SUITE}.cpp_ffi_layout_parity": case_cpp_ffi_layout,
    f"{SUITE}.neg_injected_div_or_spill": case_neg_injected_div_or_spill,
    f"{SUITE}.neg_wrong_branch_weight": case_neg_wrong_branch_weight,
}

if __name__ == "__main__":
    sys.exit(ledger.suite_main(SUITE, FUNCTIONS))
