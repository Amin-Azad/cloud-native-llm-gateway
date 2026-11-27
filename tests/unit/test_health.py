"""Health endpoints without a database: liveness stays up, readiness fails fast and bounded."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from llm_gateway.config import Settings
from llm_gateway.main import create_app


def _unreachable_app(repo_config_dir):
    settings = Settings(
        _env_file=None,
        database_url="postgresql://u:pw@127.0.0.1:1/none",  # nothing listens on port 1
        config_dir=repo_config_dir,
        db_connect_timeout_seconds=1,
        readiness_timeout_seconds=1.5,
    )
    return create_app(settings)


def test_healthz_ok_without_database(repo_config_dir):
    with TestClient(_unreachable_app(repo_config_dir)) as client:
        resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_readyz_503_without_database_within_bound(repo_config_dir):
    with TestClient(_unreachable_app(repo_config_dir)) as client:
        start = time.monotonic()
        resp = client.get("/readyz")
        elapsed = time.monotonic() - start
    assert resp.status_code == 503
    assert resp.json() == {"status": "not_ready", "checks": {"database": "fail"}}
    assert elapsed < 3.0
