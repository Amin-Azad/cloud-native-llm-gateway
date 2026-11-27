"""Meta-test: the PostgreSQL suite FAILS (never skips) when PostgreSQL is unreachable."""

from __future__ import annotations

import os
import subprocess
import sys

from tests.conftest import REPO_ROOT

PASSWORD = "pw-MARKER-0b7e"


def test_integration_suite_fails_without_postgres():
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLMGW_")}
    dead = f"postgresql://llm_gateway_app:{PASSWORD}@127.0.0.1:1/llm_gateway_test"
    env |= {"LLMGW_TEST_DATABASE_URL": dead, "LLMGW_TEST_MIGRATION_DATABASE_URL": dead}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/integration", "-q", "-p", "no:cacheprovider"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert "PostgreSQL is not reachable as the runtime role at llm_gateway_app@127.0.0.1:1" in output
    assert "skipped" not in output
    assert " error" in output  # every PostgreSQL test errors out
    assert PASSWORD not in output
