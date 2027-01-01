"""Run qualification suites and reconcile their results with the frozen specifications.

Exit codes: 0 if every case meets its specification, 1 if a case does not, 2 if a specification or a required tool is
unusable.
"""
import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import ledger
import prepare_host

SCRIPTS = Path(__file__).resolve().parent
# A stuck suite must end as a failure. Both limits include cold builds.
TIMEOUT_SECONDS = {"quick": 2 * 3600, "full": 8 * 3600}
TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def _terminate(signum, _frame):
    # A closing session can send both signals. The second must not interrupt the cleanup that the first one started.
    for each in TERMINATION_SIGNALS:
        signal.signal(each, lambda *_: None)
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _unwind_on_termination():
    # The default action would release the host lock and leave the running suite behind. nohup ignores SIGHUP.
    previous = {signum: signal.getsignal(signum) for signum in TERMINATION_SIGNALS}
    try:
        for signum, handler in previous.items():
            if handler != signal.SIG_IGN:
                signal.signal(signum, _terminate)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _run_program(command, timeout):
    """Run a suite in its own process group, so that nothing it started outlives it."""
    with subprocess.Popen(
        command,
        env=ledger.clean_env({"PYTHONDONTWRITEBYTECODE": "1"}),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            return child.wait(timeout)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)


def _run_suite(suite, mode, out, strict_tools):
    """Return the rows of one suite and the reasons why its program cannot be trusted."""
    program = SCRIPTS / f"run_{suite}.py"
    if not program.is_file():
        reason = f"{program.name} does not exist"
        return ledger.failed_rows(suite, mode, reason), [f"{suite}: {reason}"]
    out.mkdir(parents=True, exist_ok=True)
    results = out / ledger.RESULTS
    # A program that writes nothing must not inherit the results of an earlier run.
    results.unlink(missing_ok=True)
    command = [sys.executable, "-B", str(program), "--mode", mode, "--out-dir", str(out)]
    try:
        code = _run_program([*command, *(["--strict-tools"] if strict_tools else [])], TIMEOUT_SECONDS[mode])
        rows = ledger.read_ledger(results)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        reason = f"{program.name} left no usable results: {error}"
        return ledger.failed_rows(suite, mode, reason), [f"{suite}: {reason}"]
    return rows, [f"{suite}: {program.name} exited with {code}"] if code else []


def execute(args):
    specs = ledger.check_specs()
    suites = tuple(ledger.SUITES) if args.suite == "all" else (args.suite,)
    out = (args.out_dir or ledger.ROOT / "out" / time.strftime("%Y%m%dT%H%M%S")).resolve()
    out.mkdir(parents=True, exist_ok=True)
    results = out / ledger.RESULTS
    # An interrupted run must not leave an older ledger that looks like its own.
    results.unlink(missing_ok=True)
    records, problems = [], []
    with ledger.heavy_lock():
        report = prepare_host.inspect(suites)
        ledger.write_text(out / "host.json", json.dumps(report, indent=2, sort_keys=True) + "\n")
        for error in report["errors"]:
            print(f"tool: {error}", file=sys.stderr)
        if args.strict_tools and not report["ready"]:
            return 2
        for suite in suites:
            rows, found = _run_suite(suite, args.mode, out / suite, args.strict_tools)
            problems += found + ledger.reconcile(rows, suite, args.mode, specs[suite])
            records += rows
            ledger.write_ledger(results, records)
            counts = Counter(row["status"] for row in rows)
            print(f"{suite}: " + ", ".join(f"{count} {status}" for status, count in sorted(counts.items())), flush=True)
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"{'FAIL' if problems else 'PASS'}: {results}")
    return 1 if problems else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--suite", choices=("all", *ledger.SUITES), default="all")
    parser.add_argument("--mode", choices=ledger.MODES, default="quick")
    parser.add_argument("--strict-tools", action="store_true", help="stop if a required tool is missing or unsuitable")
    parser.add_argument("--out-dir", type=Path, help="directory for the results (default: a new one below out/)")
    args = parser.parse_args(argv)
    try:
        with _unwind_on_termination():
            return execute(args)
    except ledger.SpecError as error:
        print(f"specification: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
