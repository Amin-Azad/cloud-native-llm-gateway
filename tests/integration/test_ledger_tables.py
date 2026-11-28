"""The ledger tables: constraints that reject impossible rows, and exactly what the runtime role
may do (ADR 0002: SELECT/INSERT, plus UPDATE on the mutable columns only; no DELETE, TRUNCATE
or DDL). Real PostgreSQL."""

from __future__ import annotations

import uuid
from contextlib import contextmanager

import psycopg
import pytest

from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT
from tests.integration.ledger_support import current_period, seed_period, seed_reserved_request

RUNTIME = "llm_gateway_app"
REQUESTS_UPDATABLE = {
    "state", "settled_micro_usd", "input_tokens", "output_tokens", "uncertain_micro_usd",
    "reported_input_tokens", "reported_output_tokens", "reported_cost_micro_usd",
    "usage_breach", "cost_anomaly", "error_code", "finished_at",
}  # fmt: skip
PERIODS_UPDATABLE = {"reserved_micro_usd", "settled_micro_usd", "uncertain_micro_usd"}


def columns(conn, table: str) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'llm_gateway' AND table_name = %s",
            (table,),
        )
    }


# --------------------------------------------------------------------------- privileges


def test_runtime_role_table_privileges_are_exactly_select_and_insert(migrator_conn):
    for table in ("requests", "budget_periods"):
        granted = {
            priv
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
            if migrator_conn.execute(
                "SELECT has_table_privilege(%s, %s, %s)", (RUNTIME, f"llm_gateway.{table}", priv)
            ).fetchone()[0]
        }
        # UPDATE is not a table-level privilege: it is granted column by column.
        assert granted == {"SELECT", "INSERT"}, (table, granted)


@pytest.mark.parametrize(
    ("table", "expected"), [("requests", REQUESTS_UPDATABLE), ("budget_periods", PERIODS_UPDATABLE)]
)
def test_runtime_role_can_update_only_the_mutable_columns(migrator_conn, table, expected):
    updatable = {
        col
        for col in columns(migrator_conn, table)
        if migrator_conn.execute(
            "SELECT has_column_privilege(%s, %s, %s, 'UPDATE')",
            (RUNTIME, f"llm_gateway.{table}", col),
        ).fetchone()[0]
    }
    assert updatable == expected
    # Identity and money-defining columns are NOT in the set, by name:
    assert not updatable & {
        "id", "tenant_id", "app_id", "key_id", "model", "provider", "pricing_version",
        "input_price_micro_usd_per_1k", "output_price_micro_usd_per_1k", "budget_period",
        "estimated_micro_usd", "max_output_tokens", "input_bytes", "worker_id", "created_at",
        "budget_limit_micro_usd", "period_start",
    }  # fmt: skip


@contextmanager
def denied(conn):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with conn.transaction():  # a savepoint: the connection stays usable
            yield


def test_runtime_role_is_refused_the_statements_it_must_not_run(runtime_conn, pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    rid = seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg), 392)
    refused = [
        "DELETE FROM llm_gateway.requests",
        "DELETE FROM llm_gateway.budget_periods",
        "TRUNCATE llm_gateway.requests",
        "TRUNCATE llm_gateway.budget_periods CASCADE",
        "UPDATE llm_gateway.requests SET tenant_id = 'demo-docs'",
        "UPDATE llm_gateway.requests SET estimated_micro_usd = 0",
        "UPDATE llm_gateway.requests SET input_price_micro_usd_per_1k = 0",
        "UPDATE llm_gateway.requests SET budget_period = '2020-01-01'",
        "UPDATE llm_gateway.budget_periods SET budget_limit_micro_usd = 1",
        "UPDATE llm_gateway.budget_periods SET tenant_id = 'demo-docs'",
        "ALTER TABLE llm_gateway.requests ADD COLUMN x int",
        "ALTER TABLE llm_gateway.requests DROP CONSTRAINT requests_state_valid",
        "DROP TABLE llm_gateway.requests",
        "CREATE TABLE llm_gateway.x (a int)",
        "CREATE INDEX x ON llm_gateway.requests (model)",
        "UPDATE llm_gateway.api_keys SET revoked_at = NULL",  # ADR 0003: SELECT only
    ]
    for sql in refused:
        with denied(runtime_conn):
            runtime_conn.execute(sql)
    # What it MAY do works (and is rolled back, the fixture never commits).
    runtime_conn.execute("SELECT count(*) FROM llm_gateway.requests")
    runtime_conn.execute(
        "UPDATE llm_gateway.budget_periods SET reserved_micro_usd = reserved_micro_usd"
    )
    runtime_conn.execute(
        "UPDATE llm_gateway.requests SET state = 'released', finished_at = now() WHERE id = %s",
        (rid,),
    )
    runtime_conn.rollback()


def test_runtime_role_can_insert_but_cannot_use_other_schemas(runtime_conn, pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    runtime_conn.execute(
        "INSERT INTO llm_gateway.budget_periods (tenant_id, period_start, budget_limit_micro_usd) "
        "VALUES ('demo-retail', %s, 1)",
        (current_period(pg),),
    )
    runtime_conn.rollback()
    with denied(runtime_conn):
        runtime_conn.execute("CREATE TABLE public.x (a int)")
    del key


def test_the_ledger_migration_downgrades_and_upgrades_cleanly(pg, migrator_conn):
    """0003 can be undone and redone without touching the earlier tables (the test database is
    restored to head either way, so the other tests are unaffected)."""
    from alembic import command

    from tests.integration.conftest import alembic_config

    def tables() -> set[str]:
        migrator_conn.rollback()
        return {
            r[0]
            for r in migrator_conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'llm_gateway'"
            )
        }

    try:
        command.downgrade(alembic_config(pg.migration), "0002")
        after_downgrade = tables()
    finally:
        command.upgrade(alembic_config(pg.migration), "head")
    assert {"requests", "budget_periods"}.isdisjoint(after_downgrade)
    assert "api_keys" in after_downgrade
    assert {"requests", "budget_periods", "api_keys"} <= tables()
    privileges = migrator_conn.execute(
        "SELECT has_table_privilege(%s, 'llm_gateway.requests', 'INSERT'), "
        "has_column_privilege(%s, 'llm_gateway.requests', 'state', 'UPDATE')",
        (RUNTIME, RUNTIME),
    ).fetchone()
    assert privileges == (True, True)  # the grants come back with the tables


# --------------------------------------------------------------------------- constraints


@pytest.fixture
def row(pg, insert_key):
    """A `reserved` request (id, estimated 392) the tests try to push into impossible shapes."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    return seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg), 392)


def bad_update(migrator_conn, rid: str, sets: str) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        with migrator_conn.transaction():
            migrator_conn.execute(f"UPDATE llm_gateway.requests SET {sets} WHERE id = %s", (rid,))


@pytest.mark.parametrize(
    "sets",
    [
        "state = 'settled'",  # settled needs settled amount, tokens, finished_at
        "state = 'settled', settled_micro_usd = 1, finished_at = now()",  # tokens missing
        "state = 'settled', settled_micro_usd = 1, input_tokens = 1, output_tokens = 1, "
        "uncertain_micro_usd = 1, finished_at = now()",  # settled with an uncertain amount
        "state = 'released'",  # no finished_at
        "state = 'released', finished_at = now(), settled_micro_usd = 0",
        "state = 'unknown', finished_at = now()",  # unknown needs its uncertain amount
        "state = 'unknown', uncertain_micro_usd = 391, finished_at = now()",  # below the estimate
        "state = 'unknown', uncertain_micro_usd = 392",  # no finished_at
        "state = 'bogus'",
        "finished_at = now()",  # reserved with finished_at
        "uncertain_micro_usd = 392",  # reserved with an uncertain amount
        "cost_anomaly = true",  # reserved and anomalous
        "reported_input_tokens = 5",  # reported usage without a recorded breach
        "state = 'unknown', uncertain_micro_usd = 392, finished_at = now(), usage_breach = 'x'",
        "settled_micro_usd = -1",
        "error_code = 'Has-Capitals'",
    ],
)
def test_impossible_request_rows_are_rejected(migrator_conn, row, sets):
    bad_update(migrator_conn, row, sets)


def test_valid_final_shapes_are_accepted(migrator_conn, row):
    migrator_conn.execute(
        "UPDATE llm_gateway.requests SET state = 'unknown', uncertain_micro_usd = 500, "
        "finished_at = now(), usage_breach = 'both', reported_input_tokens = 1, "
        "reported_output_tokens = NULL, cost_anomaly = true, error_code = 'adapter_invalid_result' "
        "WHERE id = %s",
        (row,),
    )
    migrator_conn.rollback()


def test_period_and_request_structure_is_enforced(migrator_conn, pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    seed_period(pg, RETAIL_TENANT, period)

    def rejected(error, sql, params=()):
        with pytest.raises(error):
            with migrator_conn.transaction():
                migrator_conn.execute(sql, params)

    check, fk = psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation
    insert_period = (
        "INSERT INTO llm_gateway.budget_periods (tenant_id, period_start, budget_limit_micro_usd) "
        "VALUES (%s, %s, %s)"
    )
    rejected(check, insert_period, ("demo-docs", "2026-11-15", 1))  # not the first of a month
    rejected(check, insert_period, ("demo-docs", "2026-11-01", -1))
    rejected(check, insert_period, ("Bad Tenant", "2026-11-01", 1))
    rejected(
        check,
        "UPDATE llm_gateway.budget_periods SET uncertain_micro_usd = -1 WHERE tenant_id = %s",
        (RETAIL_TENANT,),
    )
    request = (
        "INSERT INTO llm_gateway.requests (id, tenant_id, app_id, key_id, model, provider, "
        "pricing_version, input_price_micro_usd_per_1k, output_price_micro_usd_per_1k, "
        "budget_period, max_output_tokens, input_bytes, state, estimated_micro_usd, worker_id) "
        "VALUES (%s, %s, 'a', %s, 'm', 'mock', 'v', 1, 1, %s, 1, 1, 'reserved', 1, 'w')"
    )
    rejected(fk, request, (uuid.uuid4(), RETAIL_TENANT, "nokeynokeynokey2", period))  # no such key
    rejected(fk, request, (uuid.uuid4(), "demo-docs", key.key_id, period))  # no period row
    rejected(check, request.replace("1, 1, 'reserved', 1,", "1, 1, 'reserved', -1,"), (uuid.uuid4(), RETAIL_TENANT, key.key_id, period))
