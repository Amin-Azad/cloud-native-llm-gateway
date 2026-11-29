"""Tests for scripts/ci_check_junit.py, the CI gate for zero skipped / complete / green runs.

Hand-written XML covers every rejection reason; two end-to-end tests feed the gate the real
JUnit file that pytest writes (one clean run, one with a skip) and run it as the workflow does
(`python -I scripts/ci_check_junit.py --min-tests N FILE`).
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "ci_check_junit.py"
SECRET = "SECRET-MARKER-5d1f"
GATE = ["gate", "--min-tests", "1"]  # argv prefix for direct gate.main() calls


def _load():
    spec = importlib.util.spec_from_file_location("ci_check_junit", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses looks its own module up here
    spec.loader.exec_module(module)
    return module


gate = _load()

PASS = '<testcase classname="t" name="ok"/>'
SKIP = f'<testcase classname="t" name="s"><skipped message="{SECRET}"/></testcase>'
FAIL = f'<testcase classname="t" name="f"><failure message="{SECRET}">trace {SECRET}</failure></testcase>'
ERROR = f'<testcase classname="t" name="e"><error message="{SECRET}">trace</error></testcase>'


def suite(*cases: str, **attrs: object) -> str:
    attributes = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f'<?xml version="1.0"?><testsuites><testsuite name="pytest"{attributes}>{"".join(cases)}</testsuite></testsuites>'


def run_gate(tmp_path: Path, xml: str | None, min_tests: int | str = 1):
    """Run the gate as the workflow does. `--min-tests` is required by the script; the helper
    defaults it to 1, which every passing fixture below satisfies, so a rejection test is not
    decided by the floor."""
    path = tmp_path / "junit.xml"
    if xml is not None:
        path.write_text(xml)
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--min-tests", str(min_tests), str(path)],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip


# --------------------------------------------------------------------------- accepted


def test_a_complete_green_run_is_accepted(tmp_path):
    proc = run_gate(tmp_path, suite(PASS, PASS, tests=2, failures=0, errors=0, skipped=0))
    assert proc.returncode == 0
    assert "tests=2 passed=2 failed=0 errors=0 skipped=0" in proc.stdout


def test_a_bare_testsuite_root_is_accepted(tmp_path):
    xml = f'<testsuite name="pytest" tests="1">{PASS}</testsuite>'
    assert run_gate(tmp_path, xml).returncode == 0


# --------------------------------------------------------------------------- rejected


@pytest.mark.parametrize(
    ("xml", "reason"),
    [
        (suite(PASS, SKIP, tests=2), "1 test(s) skipped"),
        (suite(PASS, FAIL, tests=2), "1 test(s) failed"),
        (suite(PASS, ERROR, tests=2), "1 test(s) errored"),
        (suite(tests=0), "no tests were run"),
        (suite(), "no tests were run"),
    ],
    ids=["skipped", "failed", "errored", "empty-with-attribute", "empty"],
)
def test_incomplete_or_unclean_runs_are_rejected(tmp_path, xml, reason):
    proc = run_gate(tmp_path, xml)
    assert proc.returncode == 1
    assert reason in proc.stderr


def test_a_skipped_count_in_the_attributes_alone_is_rejected(tmp_path):
    proc = run_gate(tmp_path, suite(PASS, tests=1, skipped=1))
    assert proc.returncode == 1 and "skipped" in proc.stderr


def test_failures_and_errors_in_the_attributes_alone_are_rejected(tmp_path):
    assert run_gate(tmp_path, suite(PASS, tests=1, failures=1)).returncode == 1
    assert run_gate(tmp_path, suite(PASS, tests=1, errors=1)).returncode == 1


def test_a_tests_attribute_that_disagrees_with_the_cases_is_rejected(tmp_path):
    proc = run_gate(tmp_path, suite(PASS, tests=5))
    assert proc.returncode == 1 and "disagrees" in proc.stderr


@pytest.mark.parametrize(
    "xml",
    [
        None,  # file missing
        "",  # empty file
        "<testsuites><testsuite",  # truncated
        "not xml at all",
        "<html><body/></html>",  # wrong root
        "<testsuites/>",  # no testsuite inside
        suite(PASS, tests="many"),  # non-integer attribute
        suite(PASS, tests=-1),  # negative attribute
    ],
    ids=[
        "missing", "empty-file", "truncated", "not-xml", "wrong-root", "no-suite",
        "non-integer", "negative",
    ],
)  # fmt: skip
def test_missing_or_malformed_files_are_rejected(tmp_path, xml):
    proc = run_gate(tmp_path, xml)
    assert proc.returncode == 1
    assert "REJECTED" in proc.stderr


# --------------------------------------------------------------------------- minimum count
# `--min-tests N` is required. The comparison uses the passing test cases counted from the
# elements, after every consistency check, never the `tests` attribute alone.


def test_a_run_below_the_floor_is_rejected(tmp_path):
    proc = run_gate(tmp_path, suite(PASS, PASS, tests=2), min_tests=3)
    assert proc.returncode == 1
    assert "only 2 test(s) passed; at least 3 are required" in proc.stderr
    assert "tests=2 passed=2" in proc.stdout  # the usual counts line is unchanged


@pytest.mark.parametrize("floor", [2, 1], ids=["equal-to-the-floor", "above-the-floor"])
def test_a_run_at_or_above_the_floor_is_accepted(tmp_path, floor):
    proc = run_gate(tmp_path, suite(PASS, PASS, tests=2), min_tests=floor)
    assert proc.returncode == 0
    assert "tests=2 passed=2" in proc.stdout


@pytest.mark.parametrize("bad", ["abc", "0", "-3"], ids=["not-a-number", "zero", "negative"])
def test_the_floor_must_be_a_positive_integer(tmp_path, bad):
    proc = run_gate(tmp_path, suite(PASS, tests=1), min_tests=bad)
    assert proc.returncode == 2
    assert "usage" in proc.stderr and "positive integer" in proc.stderr


def test_the_floor_is_required(tmp_path):
    path = tmp_path / "junit.xml"
    path.write_text(suite(PASS, tests=1))
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(path)], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 2
    assert "usage" in proc.stderr and "--min-tests" in proc.stderr


def test_failures_skips_and_errors_are_rejected_even_when_the_floor_is_met(tmp_path):
    """Plenty of passing tests (floor 5, 6 present): the floor is satisfied, so each of these
    runs is rejected for its own reason, never for the minimum."""
    for bad, reason in ((SKIP, "skipped"), (FAIL, "failed"), (ERROR, "errored")):
        proc = run_gate(tmp_path, suite(*[PASS] * 5, bad, tests=6), min_tests=5)
        assert proc.returncode == 1 and reason in proc.stderr
        assert "--min-tests" not in proc.stderr


# --------------------------------------------------------------------------- structure

TAG ="TAGNAME-MARKER-7c3e"  # an arbitrary tag name that must never be echoed


@pytest.mark.parametrize(
    ("xml", "reason"),
    [
        # a testcase next to a valid suite, directly under <testsuites>
        (f'<testsuites><testsuite tests="1">{PASS}</testsuite>{PASS}</testsuites>', "holds"),
        # a testcase hidden in some other element of a suite
        (f'<testsuite tests="1">{PASS}<properties>{PASS}</properties></testsuite>', "outside"),
        # a testcase inside another testcase
        (f'<testsuite tests="1"><testcase name="a">{PASS}</testcase></testsuite>', "outside"),
        # a failing testcase that sits outside any suite must not be ignored
        (f'<testsuites><testsuite tests="1">{PASS}</testsuite>{FAIL}</testsuites>', "holds"),
        # a nested suite
        (f'<testsuite><testsuite tests="1">{PASS}</testsuite></testsuite>', "nested"),
        (f'<testsuites><testsuite><testsuite>{PASS}</testsuite></testsuite></testsuites>', "nested"),
        # something else than suites under <testsuites>
        (f'<testsuites><testsuite tests="1">{PASS}</testsuite><{TAG}/></testsuites>', "holds"),
        (f"<testsuites><{TAG}>{PASS}</{TAG}></testsuites>", "holds"),
        # a bare testcase or an unknown element as the root
        (PASS, "unexpected root"),
        (f"<{TAG}><testsuite>{PASS}</testsuite></{TAG}>", "unexpected root"),
    ],
    ids=[
        "orphan-under-testsuites", "orphan-in-properties", "orphan-in-testcase",
        "failing-orphan", "nested-suite", "nested-suite-in-testsuites", "foreign-sibling",
        "foreign-only", "bare-testcase-root", "unknown-root",
    ],
)  # fmt: skip
def test_unsupported_structures_are_rejected_without_echoing_tag_names(tmp_path, xml, reason):
    proc = run_gate(tmp_path, xml)
    assert proc.returncode == 1
    assert reason in proc.stderr
    assert TAG not in proc.stdout + proc.stderr


def test_a_suite_with_properties_and_system_output_is_still_accepted(tmp_path):
    xml = (
        '<testsuites><testsuite name="pytest" tests="1">'
        '<properties><property name="k" value="v"/></properties>'
        f"{PASS}<system-out>text</system-out></testsuite></testsuites>"
    )
    assert run_gate(tmp_path, xml).returncode == 0


def test_several_suites_are_summed(tmp_path):
    xml = (
        f'<testsuites><testsuite tests="1">{PASS}</testsuite>'
        f'<testsuite tests="2">{PASS}{PASS}</testsuite></testsuites>'
    )
    proc = run_gate(tmp_path, xml)
    assert proc.returncode == 0 and "tests=3 passed=3" in proc.stdout


# --------------------------------------------------------------------------- output and usage


def test_output_is_aggregate_counts_only(tmp_path):
    proc = run_gate(tmp_path, suite(PASS, FAIL, SKIP, ERROR, tests=4))
    assert proc.returncode == 1
    assert SECRET not in proc.stdout + proc.stderr
    assert 'name="f"' not in proc.stdout + proc.stderr
    assert "tests=4 passed=1 failed=1 errors=1 skipped=1" in proc.stdout


def test_wrong_usage_exits_2():
    for args in ([], ["a", "b"]):
        proc = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, timeout=30
        )
        assert proc.returncode == 2 and "usage" in proc.stderr


def test_read_counts_rejects_a_directory(tmp_path):
    with pytest.raises(gate.GateError):
        gate.read_counts(tmp_path)


# --------------------------------------------------------------------------- real pytest output


def _pytest_junit(tmp_path: Path, source: str) -> tuple[int, Path]:
    """Run a one-file pytest suite in a clean directory and return (exit code, its JUnit file),
    written with the same options the workflow uses."""
    (tmp_path / "test_sample.py").write_text(source)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    junit = tmp_path / "junit.xml"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LLMGW_", "PYTEST_"))}
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
            f"--junitxml={junit}", "-o", "junit_logging=no", "test_sample.py",
        ],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    return proc.returncode, junit


def test_gate_accepts_the_junit_file_of_a_clean_pytest_run(tmp_path):
    code, junit = _pytest_junit(tmp_path, "def test_a():\n    pass\n\ndef test_b():\n    pass\n")
    assert code == 0
    assert gate.read_counts(junit) == gate.Counts(tests=2, passed=2, failed=0, errors=0, skipped=0)
    assert gate.main(GATE + [str(junit)]) == 0


def test_gate_rejects_a_pytest_run_that_exits_0_but_skipped_a_test(tmp_path):
    source = "import pytest\n\ndef test_a():\n    pass\n\ndef test_b():\n    pytest.skip('x')\n"
    code, junit = _pytest_junit(tmp_path, source)
    assert code == 0  # pytest itself is happy: exactly the case the gate exists for
    counts = gate.read_counts(junit)
    assert (counts.tests, counts.skipped) == (2, 1)
    assert gate.main(GATE + [str(junit)]) == 1


def test_gate_also_rejects_xfail_and_a_failed_run(tmp_path):
    # Each source also holds one passing test (test_ok), so the floor of 1 is met and the run
    # is rejected for the xfail / the failure, not for the minimum count.
    code, junit = _pytest_junit(
        tmp_path,
        "import pytest\n\ndef test_ok():\n    pass\n\n@pytest.mark.xfail\ndef test_a():\n"
        "    assert False\n",
    )
    assert code == 0 and gate.main(GATE + [str(junit)]) == 1  # recorded as skipped
    code, junit = _pytest_junit(
        tmp_path, "def test_ok():\n    pass\n\ndef test_a():\n    assert False\n"
    )
    assert code != 0 and gate.main(GATE + [str(junit)]) == 1
