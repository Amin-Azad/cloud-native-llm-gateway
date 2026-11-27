"""Readiness against real PostgreSQL, using only the runtime role."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from llm_gateway.config import Settings
from llm_gateway.main import create_app

pytestmark = pytest.mark.postgres


def test_readyz_200_with_real_database(pg, repo_config_dir):
    settings = Settings(_env_file=None, database_url=pg.runtime, config_dir=repo_config_dir)
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        resp = client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready"}
