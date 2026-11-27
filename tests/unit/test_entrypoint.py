"""`python -m llm_gateway` refuses to start on bad config without leaking values."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from llm_gateway import __main__ as entrypoint

PASSWORD = "pw-MARKER-91c2"
VALUE_MARKER = "Display-MARKER-5e8d"


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLMGW_")}
    env.update(extra)
    return env


def _bad_config(tmp_path: Path, repo_config_dir: Path) -> Path:
    cfg = tmp_path / "config"
    shutil.copytree(repo_config_dir, cfg)
    tenant = cfg / "tenants" / "demo-retail.yaml"
    text = tenant.read_text()
    for old, new in (
        ("display_name: Demo Retail Co", f"display_name: {VALUE_MARKER}"),
        ('monthly_budget_usd: "5.00"', 'monthly_budget_usd: "5.1234567"'),
        ("cache: none", f"cache: {VALUE_MARKER}"),
    ):
        # A silent no-op replace would make the "not leaked" assertions pass vacuously.
        assert text.count(old) == 1, f"fixture drift: {old!r} not found exactly once"
        text = text.replace(old, new)
    tenant.write_text(text)
    written = tenant.read_text()
    assert written.count(VALUE_MARKER) == 2
    assert '"5.1234567"' in written
    return cfg


def test_bad_config_dir_exits_nonzero_without_values(tmp_path, repo_config_dir):
    cfg = _bad_config(tmp_path, repo_config_dir)
    proc = subprocess.run(
        [sys.executable, "-m", "llm_gateway"],
        cwd=tmp_path,  # no .env fallback from the repo
        env=_clean_env(
            LLMGW_DATABASE_URL=f"postgresql://llm_gateway_app:{PASSWORD}@127.0.0.1:1/x",
            LLMGW_CONFIG_DIR=str(cfg),
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == entrypoint.EXIT_INVALID_CONFIG
    assert proc.stderr == ""
    (line,) = [json.loads(x) for x in proc.stdout.splitlines() if x.strip()]
    assert line["event"] == "startup_refused"
    assert any("monthly_budget_usd" in e for e in line["errors"])
    assert any("cache" in e for e in line["errors"])
    for leaked in (PASSWORD, VALUE_MARKER, "5.1234567", "Traceback"):
        assert leaked not in output


def test_missing_database_url_exits_nonzero(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "llm_gateway"],
        cwd=tmp_path,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == entrypoint.EXIT_INVALID_CONFIG
    assert "settings: database_url: Field required" in proc.stdout


def test_unexpected_startup_error_logs_type_only(monkeypatch, capsys, repo_config_dir):
    def boom(_settings):
        raise RuntimeError(f"unexpected {PASSWORD}")

    monkeypatch.setenv("LLMGW_DATABASE_URL", f"postgresql://u:{PASSWORD}@127.0.0.1:1/x")
    monkeypatch.setenv("LLMGW_CONFIG_DIR", str(repo_config_dir))
    monkeypatch.setattr(entrypoint, "create_app", boom)
    assert entrypoint.main() == entrypoint.EXIT_STARTUP_ERROR
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert PASSWORD not in output
    assert "Traceback" not in output
    line = json.loads(captured.out.strip().splitlines()[-1])
    assert line["event"] == "startup_failed"
    assert line["error_type"] == "RuntimeError"


@pytest.fixture(autouse=True)
def _reset_logging():
    yield
    import logging

    logging.getLogger().handlers.clear()
