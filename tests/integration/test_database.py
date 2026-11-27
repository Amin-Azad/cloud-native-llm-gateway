"""Effective PostgreSQL permissions and migration state, verified on real PostgreSQL 17."""

from __future__ import annotations

import psycopg
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from psycopg import errors

from tests.integration.conftest import alembic_config

pytestmark = pytest.mark.postgres

APP = "llm_gateway_app"
MIGRATOR = "llm_gateway_migrator"
SCHEMA = "llm_gateway"


def test_server_is_postgresql_17(runtime_conn):
    assert runtime_conn.info.server_version // 10000 == 17


def test_connected_as_expected_roles(runtime_conn, migrator_conn):
    assert runtime_conn.execute("SELECT current_user").fetchone()[0] == APP
    assert migrator_conn.execute("SELECT current_user").fetchone()[0] == MIGRATOR


def test_migrations_at_head(pg, migrator_conn):
    head = ScriptDirectory.from_config(alembic_config(pg.migration)).get_current_head()
    (version,) = migrator_conn.execute(f"SELECT version_num FROM {SCHEMA}.alembic_version").fetchone()
    assert head, "no Alembic script head found"
    assert version == head, "database revision differs from the script head"


def test_migrations_refuse_a_non_migrator_identity(pg, migrator_conn):
    """The runtime role (never a superuser) must not be able to run migrations."""
    before = migrator_conn.execute(f"SELECT version_num FROM {SCHEMA}.alembic_version").fetchone()
    migrator_conn.rollback()
    with pytest.raises(RuntimeError, match="must run as llm_gateway_migrator"):
        command.upgrade(alembic_config(pg.runtime), "head")
    after = migrator_conn.execute(f"SELECT version_num FROM {SCHEMA}.alembic_version").fetchone()
    assert after == before


def test_roles_have_no_elevated_attributes(runtime_conn):
    rows = runtime_conn.execute(
        """SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolreplication,
                  rolcanlogin
           FROM pg_roles WHERE rolname = ANY(%s) ORDER BY rolname""",
        [[APP, MIGRATOR]],
    ).fetchall()
    assert [r[0] for r in rows] == [APP, MIGRATOR]
    for name, superuser, createrole, createdb, bypassrls, replication, login in rows:
        assert (superuser, createrole, createdb, bypassrls, replication) == (False,) * 5, name
        assert login, name


def test_schema_owned_by_migrator_not_runtime(runtime_conn):
    (owner,) = runtime_conn.execute(
        "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = %s", [SCHEMA]
    ).fetchone()
    assert owner == MIGRATOR
    assert not runtime_conn.execute("SELECT pg_has_role(%s, %s, 'MEMBER')", [APP, MIGRATOR]).fetchone()[0]


def test_alembic_version_owned_by_migrator(runtime_conn):
    (owner,) = runtime_conn.execute(
        "SELECT tableowner FROM pg_tables WHERE schemaname = %s AND tablename = 'alembic_version'",
        [SCHEMA],
    ).fetchone()
    assert owner == MIGRATOR


@pytest.mark.parametrize(
    ("check", "args", "expected"),
    [
        ("has_database_privilege(%s, current_database(), 'CONNECT')", [APP], True),
        ("has_database_privilege(%s, current_database(), 'CREATE')", [APP], False),
        ("has_database_privilege(%s, current_database(), 'TEMPORARY')", [APP], False),
        ("has_schema_privilege(%s, 'llm_gateway', 'USAGE')", [APP], True),
        ("has_schema_privilege(%s, 'llm_gateway', 'CREATE')", [APP], False),
        ("has_schema_privilege(%s, 'public', 'USAGE')", [APP], False),
        ("has_schema_privilege(%s, 'public', 'CREATE')", [APP], False),
        (
            "has_table_privilege(%s, 'llm_gateway.alembic_version', "
            "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')",
            [APP],
            False,
        ),
        ("has_database_privilege(%s, current_database(), 'CREATE')", [MIGRATOR], False),
        ("has_database_privilege(%s, current_database(), 'TEMPORARY')", [MIGRATOR], False),
        ("has_schema_privilege(%s, 'llm_gateway', 'CREATE')", [MIGRATOR], True),
        ("has_schema_privilege(%s, 'public', 'CREATE')", [MIGRATOR], False),
    ],
)
def test_effective_privileges(runtime_conn, check, args, expected):
    assert runtime_conn.execute(f"SELECT {check}", args).fetchone()[0] is expected


def test_public_has_no_privileges_on_database_or_schemas(runtime_conn):
    # A NULL ACL means "defaults", which include PUBLIC CONNECT/TEMPORARY on databases.
    (datacl_is_null,) = runtime_conn.execute(
        "SELECT datacl IS NULL FROM pg_database WHERE datname = current_database()"
    ).fetchone()
    assert datacl_is_null is False
    public_grants = runtime_conn.execute(
        """SELECT 'database', a.privilege_type
             FROM pg_database d, aclexplode(d.datacl) a
            WHERE d.datname = current_database() AND a.grantee = 0
           UNION ALL
           SELECT n.nspname, a.privilege_type
             FROM pg_namespace n, aclexplode(n.nspacl) a
            WHERE n.nspname IN ('public', 'llm_gateway') AND a.grantee = 0"""
    ).fetchall()
    assert public_grants == []


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE llm_gateway.probe (id int)",
        "CREATE TABLE public.probe (id int)",
        "CREATE TEMP TABLE probe (id int)",
        "CREATE SCHEMA probe",
        "ALTER SCHEMA llm_gateway RENAME TO probe",
        "ALTER SCHEMA llm_gateway OWNER TO llm_gateway_app",
        "DROP SCHEMA llm_gateway CASCADE",
        "SELECT * FROM llm_gateway.alembic_version",
        "UPDATE llm_gateway.alembic_version SET version_num = 'x'",
    ],
)
def test_runtime_role_cannot(runtime_conn, statement):
    with pytest.raises(errors.InsufficientPrivilege):
        runtime_conn.execute(statement)
    runtime_conn.rollback()


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE ROLE probe",
        "CREATE DATABASE probe",
        "ALTER ROLE llm_gateway_app SUPERUSER",
        "CREATE TABLE public.probe (id int)",
    ],
)
def test_migrator_cannot(pg, statement):
    # autocommit: CREATE DATABASE cannot run inside a transaction block.
    with psycopg.connect(pg.migration, connect_timeout=3, autocommit=True) as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(statement)


def test_new_functions_are_not_executable_by_public(migrator_conn):
    migrator_conn.execute(
        "CREATE FUNCTION llm_gateway.probe_fn() RETURNS int LANGUAGE sql AS 'SELECT 1'"
    )
    try:
        (allowed,) = migrator_conn.execute(
            "SELECT has_function_privilege(%s, 'llm_gateway.probe_fn()', 'EXECUTE')", [APP]
        ).fetchone()
        assert allowed is False
    finally:
        migrator_conn.rollback()
