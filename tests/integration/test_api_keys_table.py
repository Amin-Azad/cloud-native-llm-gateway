"""llm_gateway.api_keys on real PostgreSQL: grants, constraints, and search_path independence."""

from __future__ import annotations

import asyncio

import psycopg
import pytest
from psycopg import errors
from psycopg_pool import AsyncConnectionPool

from llm_gateway.auth import Authenticator, generate_key
from llm_gateway.config import load_config
from tests.integration.conftest import FAST_HASHER, RETAIL_APP, RETAIL_TENANT

INSERT = (
    "INSERT INTO llm_gateway.api_keys (key_id, app_id, tenant_id, secret_hash) "
    "VALUES (%s, %s, %s, %s)"
)


def _row(**overrides):
    key = generate_key(FAST_HASHER)
    values = {
        "key_id": key.key_id,
        "app_id": RETAIL_APP,
        "tenant_id": RETAIL_TENANT,
        "secret_hash": key.secret_hash,
    }
    values.update(overrides)
    return tuple(values.values())


# --------------------------------------------------------------------------- privileges


def test_runtime_role_can_select_but_not_write(runtime_conn, insert_key):
    insert_key(RETAIL_APP, RETAIL_TENANT)
    assert runtime_conn.execute("SELECT count(*) FROM llm_gateway.api_keys").fetchone()[0] == 1
    for statement, params in (
        (INSERT, _row()),
        ("UPDATE llm_gateway.api_keys SET revoked_at = now()", ()),
        ("DELETE FROM llm_gateway.api_keys", ()),
        ("TRUNCATE llm_gateway.api_keys", ()),
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            runtime_conn.execute(statement, params)
        runtime_conn.rollback()


def test_migration_role_can_insert(migrator_conn, clean_api_keys):
    migrator_conn.execute(INSERT, _row())
    migrator_conn.commit()


# --------------------------------------------------------------------------- constraints


@pytest.mark.parametrize(
    "override",
    [
        {"key_id": "ABCDEFGHIJKLMNOP"},  # uppercase
        {"key_id": "abcdefghijklmn01"},  # 0 and 1 are outside the base32 alphabet
        {"key_id": "abcdefghijklmno"},  # 15 characters
        {"key_id": "abcdefghijklmnop_"},  # contains '_'
        {"app_id": "Bad App"},
        {"tenant_id": ""},
        {"secret_hash": "plaintext-secret"},  # only Argon2id strings are accepted
    ],
)
def test_check_constraints_reject_bad_rows(migrator_conn, clean_api_keys, override):
    with pytest.raises(errors.CheckViolation):
        migrator_conn.execute(INSERT, _row(**override))
    migrator_conn.rollback()


def test_key_id_is_unique(migrator_conn, clean_api_keys):
    row = _row()
    migrator_conn.execute(INSERT, row)
    with pytest.raises(errors.UniqueViolation):
        migrator_conn.execute(INSERT, row)
    migrator_conn.rollback()


# --------------------------------------------------------------------------- search_path


def test_unqualified_table_name_fails_when_search_path_is_public(pg):
    """Premise of the next test: with this connection option the bare name does not resolve,
    although the bootstrap script sets the role's search_path to llm_gateway."""
    with psycopg.connect(pg.runtime, options="-c search_path=public", connect_timeout=3) as conn:
        assert conn.execute("SHOW search_path").fetchone()[0] == "public"
        with pytest.raises(errors.UndefinedTable):
            conn.execute("SELECT 1 FROM api_keys")


def test_auth_query_does_not_depend_on_the_role_search_path(pg, repo_config_dir, insert_key):
    """Runs the real Authenticator with the runtime role's search_path forced to `public`.
    An unqualified table name in auth.py would make this fail."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    config = load_config(repo_config_dir)

    async def authenticate():
        pool = AsyncConnectionPool(
            pg.runtime,
            min_size=1,
            max_size=1,
            kwargs={"options": "-c search_path=public", "connect_timeout": 3},
            open=False,
        )
        await pool.open(wait=True, timeout=5)
        try:
            return await Authenticator(pool, config, 2).authenticate(f"Bearer {key.key}")
        finally:
            await pool.close()

    principal = asyncio.run(authenticate())
    assert (principal.key_id, principal.app_id, principal.tenant_id) == (
        key.key_id,
        RETAIL_APP,
        RETAIL_TENANT,
    )
