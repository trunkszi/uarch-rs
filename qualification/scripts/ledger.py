"""Frozen specifications, ledger records, the host lock and targeted builds shared by every qualification suite."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = ROOT.parent
LOCK_PATH = Path("/run/lock/uarch-rs-qual.lock")
# Each suite with its number of negative controls.
SUITES = {
    "abi_codegen_matrix": 2,
    "compile_contract": 1,
    "formal_fuzz_san": 1,
    "domain_isa_matrix": 1,
    "coherence_c2c_tma": 1,
    "gem5_o3_and_parity": 1,
}
MODES = ("quick", "full")
SCHEMA = "result_schema.json"
MATRICES = ("codegen_contract_matrix.json", "formal_domain_matrix.json", "hardware_parity_matrix.json")
RESULTS = "results.jsonl"
BUILD_JOBS = "3"


class SpecError(ValueError):
    """A frozen specification is altered, incomplete or inconsistent."""


@dataclass(frozen=True)
class RunContext:
    """What a case needs to know about its run. The parameters come from the specification of its suite."""

    mode: str
    out_dir: Path
    strict_tools: bool
    parameters: dict


def clean_env(extra=None):
    """The environment for child processes. It never contains LD_PRELOAD, which would replace their allocator."""
    env = {**os.environ, **(extra or {})}
    env.pop("LD_PRELOAD", None)
    return env


# Host lock


def _open_lock():
    # Open an existing file without O_CREAT: Linux rejects O_CREAT for another user's file in a sticky directory.
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    while True:
        with contextlib.suppress(FileNotFoundError):
            return os.open(LOCK_PATH, flags)
        with contextlib.suppress(FileExistsError):
            return os.open(LOCK_PATH, flags | os.O_CREAT | os.O_EXCL, 0o644)


@contextlib.contextmanager
def heavy_lock():
    """Serialize heavy runs on this host. Children see QUAL_LOCK_HELD=1 and do not wait for their parent."""
    inherited = os.environ.get("QUAL_LOCK_HELD")
    descriptor = _open_lock()
    try:
        # A leftover variable still takes a free lock. If the lock is busy, the holder counts as the parent.
        with contextlib.suppress(BlockingIOError):
            fcntl.flock(descriptor, fcntl.LOCK_EX | (fcntl.LOCK_NB if inherited == "1" else 0))
        os.environ["QUAL_LOCK_HELD"] = "1"
        try:
            yield
        finally:
            if inherited is None:
                del os.environ["QUAL_LOCK_HELD"]
            else:
                os.environ["QUAL_LOCK_HELD"] = inherited
    finally:
        os.close(descriptor)


# Specifications


def _read_json(name):
    return json.loads((ROOT / "spec" / name).read_text(encoding="utf-8"))


def _check_sums():
    expected = {SCHEMA, *MATRICES}
    present = {path.name for path in (ROOT / "spec").glob("*.json")}
    listed = {}
    for line in (ROOT / "spec/SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if name in listed:
            raise SpecError(f"duplicate checksum for {name}")
        listed[name] = digest
    if not expected == present == listed.keys():
        raise SpecError("SHA256SUMS does not list exactly the frozen files")
    for name, digest in listed.items():
        if hashlib.sha256((ROOT / "spec" / name).read_bytes()).hexdigest() != digest:
            raise SpecError(f"checksum mismatch for {name}")


def rule_for(rule, mode):
    """The rule that applies in one mode. A rule can differ between the modes."""
    return rule[mode] if isinstance(rule, dict) and rule.keys() == set(MODES) else rule


def _is_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _valid_rule(rule):
    if isinstance(rule, dict):
        return bool(rule) and rule.keys() <= {"min", "max"} and all(map(_is_number, rule.values()))
    return type(rule) is int


def _requires_work(rules):
    """Whether some count must be positive. Limits on errors alone also hold for a case that did nothing."""
    return any((rule.get("min", 0) if isinstance(rule, dict) else rule) > 0 for rule in rules)


def _check_suite(suite, spec):
    controls = spec["negative_controls"]
    if spec.keys() != {"tools", "parameters", "cases", "negative_controls"}:
        raise SpecError(f"unexpected sections for {suite}")
    if not spec["cases"] or len(controls) != SUITES[suite] or spec["cases"].keys() & controls.keys():
        raise SpecError(f"invalid cases for {suite}")
    if not all(control.keys() == {"violation", "metrics"} and control["violation"] for control in controls.values()):
        raise SpecError(f"invalid negative controls for {suite}")
    for pattern in spec["tools"].values():
        re.compile(pattern)
    metrics = {**spec["cases"], **{case: control["metrics"] for case, control in controls.items()}}
    for case, rules in metrics.items():
        if not re.fullmatch(rf"{suite}\.[a-z0-9_]+", case):
            raise SpecError(f"invalid case name {case}")
        for mode in MODES:
            selected = [rule_for(rule, mode) for rule in rules.values()]
            if not all(map(_valid_rule, selected)) or not _requires_work(selected):
                raise SpecError(f"invalid metrics for {case} in {mode} mode")


def check_specs():
    """Verify the checksums and the consistency of all specifications, then return one entry per suite."""
    try:
        _check_sums()
        specs = {}
        for name in MATRICES:
            data = _read_json(name)
            if specs.keys() & data.keys():
                raise SpecError(f"{name} repeats a suite")
            specs.update(data)
        fields = _read_json(SCHEMA)["properties"]
        if list(specs) != list(SUITES) or fields["suite"]["enum"] != list(SUITES) or fields["mode"]["enum"] != list(MODES):
            raise SpecError("the specifications do not cover the six suites")
        for suite, spec in specs.items():
            _check_suite(suite, spec)
        return specs
    except SpecError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error) as error:
        raise SpecError(f"unreadable specification: {error!r}") from error


# Records


_JSON_TYPES = {
    "integer": lambda value: type(value) is int,
    "number": _is_number,
    "string": lambda value: isinstance(value, str),
    "object": lambda value: isinstance(value, dict),
    "null": lambda value: value is None,
}


def validate_record(row):
    """Raise ValueError unless the row satisfies the frozen schema."""
    schema = _read_json(SCHEMA)
    if not isinstance(row, dict) or row.keys() != set(schema["required"]):
        raise ValueError("a record must have exactly the fields of the schema")
    for name, rule in schema["properties"].items():
        value = row[name]
        types = [rule["type"]] if isinstance(rule["type"], str) else rule["type"]
        if (not any(_JSON_TYPES[kind](value) for kind in types)
                or value != rule.get("const", value) or value not in rule.get("enum", [value])
                or ("minLength" in rule and len(value) < rule["minLength"])
                or ("minimum" in rule and value < rule["minimum"])):
            raise ValueError(f"invalid {name}: {value!r}")
    json.dumps(row, allow_nan=False)


def record(case_id, mode, status, duration_ms=0, metrics=None, error=None):
    row = {
        "schema_version": 1,
        "repo": "uarch-rs",
        "suite": case_id.partition(".")[0],
        "case_id": case_id,
        "mode": mode,
        "status": status,
        "duration_ms": duration_ms,
        "metrics": metrics or {},
        "error": error,
    }
    validate_record(row)
    return row


def failed_rows(suite, mode, reason):
    """One FAIL for every required case, for a suite that cannot produce its own records."""
    spec = check_specs()[suite]
    return [record(case, mode, "FAIL", error=reason) for case in (*spec["cases"], *spec["negative_controls"])]


def read_ledger(path):
    rows = []
    # JSON strings may contain U+2028 and other characters that str.splitlines() treats as line ends.
    with Path(path).open(encoding="utf-8", newline="\n") as lines:
        for number, line in enumerate(lines, 1):
            try:
                row = json.loads(line)
                validate_record(row)
            except ValueError as error:
                raise ValueError(f"{path}:{number}: {error}") from error
            rows.append(row)
    if not rows:
        raise ValueError(f"{path}: empty ledger")
    return rows


def write_text(path, text):
    """Replace a file in one step, so a reader never sees a partial result."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as stream:
        staged = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            staged.chmod(0o644)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def write_ledger(path, rows):
    write_text(path, "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows))


# Reconciliation


def _meets(value, rule):
    if not _is_number(value):
        return False
    if isinstance(rule, dict):
        return rule.get("min", value) <= value <= rule.get("max", value)
    return value == rule


def _case_problems(spec, case, mode, status, metrics):
    """Every reason why this outcome does not satisfy the specification of its case."""
    control = spec["negative_controls"].get(case)
    expected = "PASS" if control is None else "NEG_CAUGHT"
    if status != expected:
        # The metrics of a failed case are often incomplete and would only repeat the failure.
        return [f"expected {expected}, got {status}"]
    problems = []
    if control is not None and metrics.get("violation") != control["violation"]:
        problems.append(f"expected violation {control['violation']}, got {metrics.get('violation')}")
    for name, rule in (spec["cases"][case] if control is None else control["metrics"]).items():
        if not _meets(metrics.get(name), rule_for(rule, mode)):
            problems.append(f"metric {name} is {metrics.get(name)!r}, required {rule_for(rule, mode)}")
    return problems


def reconcile(rows, suite, mode, spec):
    """Compare the rows of one suite with its specification and return every reason to fail the run."""
    required = [*spec["cases"], *spec["negative_controls"]]
    problems, seen = [], set()
    for row in rows:
        try:
            validate_record(row)
        except ValueError as error:
            problems.append(f"{suite}: invalid record: {error}")
            continue
        case = row["case_id"]
        if (row["suite"], row["mode"]) != (suite, mode) or case not in required:
            problems.append(f"{case}: not a {mode} case of {suite}")
            continue
        if case in seen:
            problems.append(f"{case}: repeated")
        seen.add(case)
        reported = f" ({row['error']})" if row["error"] else ""
        problems += [f"{case}: {problem}{reported}"
                     for problem in _case_problems(spec, case, mode, row["status"], row["metrics"])]
    problems += [f"{case}: missing" for case in required if case not in seen]
    return problems


# Suite programs


def _run_case(ctx, spec, case, function):
    started = time.monotonic()
    metrics, error = {}, None
    status = "NEG_CAUGHT" if case in spec["negative_controls"] else "PASS"
    try:
        metrics = function(ctx)
        json.dumps(metrics, allow_nan=False)
        problems = _case_problems(spec, case, ctx.mode, status, metrics)
        error = "; ".join(problems) or None
    except Exception as failure:  # One broken case must appear in the ledger and must not hide the others.
        metrics, error = {}, f"case aborted: {failure!r}"
    duration = round((time.monotonic() - started) * 1000, 3)
    return record(case, ctx.mode, "FAIL" if error else status, duration, metrics, error)


def suite_main(suite, functions, argv=None):
    """Command line of run_<suite>.py: run every case and write results.jsonl.

    The functions map each case identifier to a callable that takes a RunContext and returns the metrics. A negative
    control also returns the violation that its gate reported.
    """
    parser = argparse.ArgumentParser(description=f"Run the {suite} qualification suite.")
    parser.add_argument("--mode", choices=MODES, default="quick")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--strict-tools", action="store_true")
    args = parser.parse_args(argv)
    spec = check_specs()[suite]
    out = args.out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / RESULTS).unlink(missing_ok=True)
    ctx = RunContext(args.mode, out, args.strict_tools, spec["parameters"])
    rows = []
    with heavy_lock():
        for case, function in functions.items():
            rows.append(_run_case(ctx, spec, case, function))
            write_ledger(out / RESULTS, rows)
    problems = reconcile(rows, suite, args.mode, spec)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


# Builds


def build_env(build_dir, extra=None):
    """The environment for a build: bounded parallelism and temporary files inside the build tree."""
    temporary = Path(build_dir) / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    values = {
        **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(temporary)),
        "CARGO_BUILD_JOBS": BUILD_JOBS,
        "CMAKE_BUILD_PARALLEL_LEVEL": BUILD_JOBS,
    }
    if extra:
        values.update(extra)
    return clean_env(values)


def build_driver(*bins, profile="release", target_subdir="drivers", toolchain=None, extra_env=None):
    """Build named qualification driver binaries in qualification/target/<subdir> and return the bin directory."""
    if not bins or "all" in bins:
        raise ValueError("name the driver binaries to build")
    if profile not in ("debug", "release"):
        raise ValueError(f"unsupported profile {profile}")
    directory = ROOT / "target" / target_subdir
    command = ["cargo"]
    if toolchain:
        command.append(f"+{toolchain.lstrip('+')}")
    command += [
        "build",
        "--manifest-path",
        str(ROOT / "Cargo.toml"),
        "--locked",
        "--target-dir",
        str(directory),
    ]
    if profile == "release":
        command.append("--release")
    for binary in bins:
        command += ["--bin", binary]
    subprocess.run(command, cwd=ROOT, env=build_env(directory, extra_env), stdin=subprocess.DEVNULL, check=True)
    return directory / profile
