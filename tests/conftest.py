"""Shared fixtures that need no database. PostgreSQL fixtures live in tests/integration/."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo_config_dir() -> Path:
    return REPO_ROOT / "config"
