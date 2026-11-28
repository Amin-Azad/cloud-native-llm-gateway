"""Shared fixtures that need no database. PostgreSQL fixtures live in tests/integration/."""

from __future__ import annotations

import io
import logging
from pathlib import Path

import pytest

from llm_gateway.log import configure_logging

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def log_stream():
    """JSON log lines of the test, as text. Handlers are cleared afterwards."""
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    yield stream
    logging.getLogger().handlers.clear()


@pytest.fixture
def repo_config_dir() -> Path:
    return REPO_ROOT / "config"
