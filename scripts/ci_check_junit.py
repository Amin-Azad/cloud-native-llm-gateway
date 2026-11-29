#!/usr/bin/env python3
"""CI gate for pytest's JUnit XML: fail unless the run is complete and fully green.

Usage: python3 -I scripts/ci_check_junit.py --min-tests N <junit.xml>

pytest's own exit status is NOT touched: the workflow runs pytest in its own step (which fails
the job by itself) and runs this gate afterwards, so a failing pytest is never masked. The gate
adds what pytest's exit status does not say: the file must exist and parse, the run must not be
empty, nothing may be skipped (an xfail is recorded as skipped, so it is rejected too), and at
least N tests must have passed.

Rejected: missing file, malformed XML, unexpected root, any layout other than <testsuites> of
<testsuite> or a bare <testsuite> (nested suites, orphan test cases, other children of
<testsuites>), no test cases, a `tests` attribute that disagrees with the test cases, any
skipped, failed or errored test, and fewer than N passing tests.

--min-tests is required and has no default, so the check cannot be dropped by omission. N is a
positive integer written into the workflow by hand. It is compared with the number of passing
test cases counted from the elements, after every consistency check above, never with the
unverified `tests` attribute. It is a tripwire against tests disappearing, not proof that every
intended test ran.

Output is aggregate counts only. Test names, messages, tracebacks and tag names from the file are
never printed, because a failure can carry sensitive text.

Exit codes: 0 accepted, 1 rejected, 2 wrong usage (including a missing or invalid --min-tests).
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


class GateError(Exception):
    """The file cannot be trusted (missing, malformed or inconsistent)."""


@dataclass(frozen=True)
class Counts:
    tests: int
    passed: int
    failed: int
    errors: int
    skipped: int

    def summary(self) -> str:
        return (
            f"tests={self.tests} passed={self.passed} failed={self.failed} "
            f"errors={self.errors} skipped={self.skipped}"
        )


def _attribute(suite: ET.Element, name: str) -> int | None:
    raw = suite.get(name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise GateError(f"attribute {name!r} is not an integer") from None
    if value < 0:
        raise GateError(f"attribute {name!r} is negative")
    return value


def read_counts(path: Path) -> Counts:
    """Counts from the test case elements. Raises GateError if the file cannot be trusted."""
    try:
        root = ET.parse(path).getroot()
    except FileNotFoundError:
        raise GateError("JUnit file is missing") from None
    except (ET.ParseError, OSError):
        raise GateError("JUnit file is unreadable or not well-formed XML") from None

    # Supported layouts, as pytest writes them: <testsuites><testsuite>...</testsuite></testsuites>
    # or a bare <testsuite>. Messages never repeat tag names from the file.
    if root.tag == "testsuites":
        if any(child.tag != "testsuite" for child in root):
            raise GateError("unsupported structure: <testsuites> holds something else than suites")
        suites = list(root)
    elif root.tag == "testsuite":
        suites = [root]
    else:
        raise GateError("unexpected root element")
    if not suites:
        raise GateError("JUnit file contains no testsuite")
    if any(child.tag == "testsuite" for suite in suites for child in suite):
        raise GateError("unsupported structure: nested testsuite")

    # Test cases count only as direct children of a suite. Any other testcase is an orphan.
    cases = [case for suite in suites for case in suite.findall("testcase")]
    if len(list(root.iter("testcase"))) != len(cases):
        raise GateError("unsupported structure: test case outside a testsuite")
    failed = sum(1 for c in cases if c.find("failure") is not None)
    errors = sum(1 for c in cases if c.find("error") is not None)
    skipped = sum(1 for c in cases if c.find("skipped") is not None)
    bad = sum(
        1 for c in cases if any(c.find(tag) is not None for tag in ("failure", "error", "skipped"))
    )

    declared = [n for n in (_attribute(s, "tests") for s in suites) if n is not None]
    if len(declared) == len(suites) and sum(declared) != len(cases):
        raise GateError("the `tests` attribute disagrees with the test cases present")

    # A suite attribute that reports more problems than the elements show is never ignored.
    for attr, from_elements in (("failures", failed), ("errors", errors), ("skipped", skipped)):
        reported = sum(_attribute(s, attr) or 0 for s in suites)
        if reported > from_elements:
            if attr == "failures":
                failed = reported
            elif attr == "errors":
                errors = reported
            else:
                skipped = reported

    return Counts(
        tests=len(cases),
        passed=len(cases) - bad,
        failed=failed,
        errors=errors,
        skipped=skipped,
    )


def problems(counts: Counts, min_tests: int) -> list[str]:
    found = []
    if counts.tests == 0:
        found.append("no tests were run")
    if counts.skipped:
        found.append(f"{counts.skipped} test(s) skipped (the suite must run with zero skips)")
    if counts.failed:
        found.append(f"{counts.failed} test(s) failed")
    if counts.errors:
        found.append(f"{counts.errors} test(s) errored")
    if counts.passed < min_tests:
        found.append(
            f"only {counts.passed} test(s) passed; at least {min_tests} are required (--min-tests)"
        )
    return found


class _UsageError(Exception):
    pass


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse would call sys.exit(2); main() returns 2 instead
        raise _UsageError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="ci_check_junit.py", add_help=False, allow_abbrev=False)
    parser.add_argument("--min-tests", type=_positive_int, required=True, metavar="N")
    parser.add_argument("junit", metavar="<junit.xml>")
    return parser


def main(argv: list[str]) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv[1:])
    except _UsageError as exc:
        print(parser.format_usage().rstrip(), file=sys.stderr)
        print(f"ci_check_junit.py: error: {exc}", file=sys.stderr)
        return 2
    try:
        counts = read_counts(Path(args.junit))
    except GateError as exc:
        print(f"junit gate: REJECTED: {exc}", file=sys.stderr)
        return 1
    print(f"junit gate: {counts.summary()}")
    found = problems(counts, args.min_tests)
    for line in found:
        print(f"junit gate: REJECTED: {line}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
