"""The integration-test database guard, tested with fake values only.

No test here opens a real database connection, so none of them can touch the
`llm_gateway` database.
"""

from __future__ import annotations

import pytest

from tests.integration.conftest import (
    ConnectionFacts,
    PgUrls,
    WrongTestTarget,
    prepare_test_database,
    verify_test_database_identity,
)

PASSWORD = "PW-MARKER-9c1d"
GOOD_RUNTIME = ConnectionFacts("llm_gateway_test", "llm_gateway_app", "111")
GOOD_MIGRATION = ConnectionFacts("llm_gateway_test", "llm_gateway_migrator", "111")


def test_correct_target_passes():
    verify_test_database_identity(GOOD_RUNTIME, GOOD_MIGRATION)


@pytest.mark.parametrize(
    ("runtime", "migration", "fragment"),
    [
        (ConnectionFacts("llm_gateway", "llm_gateway_app", "111"), GOOD_MIGRATION, "'llm_gateway'"),
        (GOOD_RUNTIME, ConnectionFacts("llm_gateway", "llm_gateway_migrator", "111"), "migration"),
        (ConnectionFacts("postgres", "llm_gateway_app", "111"), GOOD_MIGRATION, "'postgres'"),
        (ConnectionFacts("llm_gateway_test", "postgres", "111"), GOOD_MIGRATION, "'postgres'"),
        (GOOD_RUNTIME, ConnectionFacts("llm_gateway_test", "llm_gateway_app", "111"), "migration"),
        # runtime and migration connections swapped
        (GOOD_MIGRATION, GOOD_RUNTIME, "authenticated as"),
        # two connections on different databases
        (GOOD_RUNTIME, ConnectionFacts("llm_gateway", "llm_gateway_migrator", "111"), "migration"),
        # same database name, different PostgreSQL servers
        (GOOD_RUNTIME, ConnectionFacts("llm_gateway_test", "llm_gateway_migrator", "222"), "different"),
    ],
)
def test_wrong_target_is_rejected(runtime, migration, fragment):
    with pytest.raises(WrongTestTarget, match=fragment):
        verify_test_database_identity(runtime, migration)


# ----------------------------------------------------------------- fixture-level behaviour


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, facts: ConnectionFacts):
        self._facts = facts

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql):
        if "current_database" in sql:
            return _FakeResult((self._facts.database, self._facts.user))
        return _FakeResult((self._facts.server_id,))


def _fake_connect(runtime: ConnectionFacts, migration: ConnectionFacts):
    by_url = {"runtime-url": runtime, "migration-url": migration}

    def connect(url, **_kwargs):
        return _FakeConn(by_url[url])

    return connect


URLS = PgUrls(runtime="runtime-url", migration="migration-url")


def test_failed_identity_check_never_invokes_alembic():
    upgrades = []
    connect = _fake_connect(
        ConnectionFacts("llm_gateway", "llm_gateway_app", "111"), GOOD_MIGRATION
    )
    with pytest.raises(pytest.fail.Exception):
        prepare_test_database(URLS, connect=connect, upgrade=lambda *a: upgrades.append(a))
    assert upgrades == []


def test_wrong_server_never_invokes_alembic():
    upgrades = []
    connect = _fake_connect(
        GOOD_RUNTIME, ConnectionFacts("llm_gateway_test", "llm_gateway_migrator", "222")
    )
    with pytest.raises(pytest.fail.Exception):
        prepare_test_database(URLS, connect=connect, upgrade=lambda *a: upgrades.append(a))
    assert upgrades == []


def test_passing_identity_check_invokes_alembic_once():
    upgrades = []
    connect = _fake_connect(GOOD_RUNTIME, GOOD_MIGRATION)
    prepare_test_database(URLS, connect=connect, upgrade=lambda *a: upgrades.append(a))
    assert len(upgrades) == 1
    assert upgrades[0][1] == "head"


def test_failure_message_contains_no_credentials():
    urls = PgUrls(
        runtime=f"postgresql://llm_gateway_app:{PASSWORD}@db/llm_gateway",
        migration=f"postgresql://llm_gateway_migrator:{PASSWORD}@db/llm_gateway",
    )
    by_url = {
        urls.runtime: ConnectionFacts("llm_gateway", "llm_gateway_app", "1"),
        urls.migration: ConnectionFacts("llm_gateway", "llm_gateway_migrator", "1"),
    }
    with pytest.raises(pytest.fail.Exception) as info:
        prepare_test_database(
            urls, connect=lambda url, **_k: _FakeConn(by_url[url]), upgrade=lambda *a: None
        )
    assert PASSWORD not in str(info.value)
    assert "postgresql://" not in str(info.value)
