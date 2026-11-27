"""The admin create-key tool, run as a real subprocess (see the run_admin fixture: empty cwd,
clean environment, search_path forced to `public`)."""

from __future__ import annotations

from llm_gateway.auth import parse_authorization
from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT

DB_FRAGMENTS = ("leakuser", "leakpw", "leakdb", "127.0.0.1", "postgresql://", "postgres://")


def _rows(migrator_conn):
    return migrator_conn.execute(
        "SELECT key_id, app_id, tenant_id, secret_hash, revoked_at FROM llm_gateway.api_keys"
    ).fetchall()


def test_create_key_prints_the_key_once_and_stores_only_a_hash(
    run_admin, pg, migrator_conn, clean_api_keys
):
    result = run_admin("create-key", "--app-id", RETAIL_APP, database_url=pg.migration)
    assert result.returncode == 0, result.stderr

    lines = result.stdout.splitlines()
    assert len(lines) == 1  # stdout carries the key and nothing else
    parsed = parse_authorization(f"Bearer {lines[0]}")
    assert parsed is not None
    key_id, secret = parsed

    ((row_key_id, app_id, tenant_id, secret_hash, revoked_at),) = _rows(migrator_conn)
    assert (row_key_id, app_id, tenant_id, revoked_at) == (key_id, RETAIL_APP, RETAIL_TENANT, None)
    assert secret_hash.startswith("$argon2id$")
    assert secret not in secret_hash
    # The key, secret and hash never reach stderr either.
    for forbidden in (lines[0], secret, secret_hash):
        assert forbidden not in result.stderr


def test_two_runs_create_two_distinct_keys(run_admin, pg, migrator_conn, clean_api_keys):
    keys = {
        run_admin("create-key", "--app-id", RETAIL_APP, database_url=pg.migration).stdout
        for _ in range(2)
    }
    assert len(keys) == 2
    assert len(_rows(migrator_conn)) == 2


def test_unknown_app_id_fails_with_empty_stdout_and_no_row(
    run_admin, pg, migrator_conn, clean_api_keys
):
    result = run_admin("create-key", "--app-id", "no-such-app", database_url=pg.migration)
    assert result.returncode != 0
    assert result.stdout == ""
    assert "not defined" in result.stderr
    assert _rows(migrator_conn) == []


def test_missing_database_setting_names_the_variable_only(run_admin, repo_config_dir):
    result = run_admin("create-key", "--app-id", RETAIL_APP, database_url=None)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "LLMGW_MIGRATION_DATABASE_URL" in result.stderr


def test_unreachable_database_prints_the_exception_type_and_no_part_of_the_url(run_admin):
    url = "postgresql://leakuser:leakpw@127.0.0.1:1/leakdb"  # nothing listens on port 1
    result = run_admin("create-key", "--app-id", RETAIL_APP, database_url=url)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "OperationalError" in result.stderr
    for fragment in DB_FRAGMENTS:
        assert fragment not in result.stderr, fragment


def test_refuses_to_insert_as_the_runtime_role(run_admin, pg, migrator_conn, clean_api_keys):
    result = run_admin("create-key", "--app-id", RETAIL_APP, database_url=pg.runtime)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "migration role" in result.stderr
    assert _rows(migrator_conn) == []
