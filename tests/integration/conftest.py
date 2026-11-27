"""Real-PostgreSQL fixtures. These tests FAIL (never skip) when PostgreSQL is unavailable.

Connection URLs come from LLMGW_TEST_DATABASE_URL (runtime role) and
LLMGW_TEST_MIGRATION_DATABASE_URL (migration role): real environment variables first,
the repo's .env as fallback. Error messages name user/host/port/database, never passwords.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from tests.conftest import REPO_ROOT

START_HINT = "Start it with: scripts/dev-env.sh (once) && docker compose up -d postgres"


class _TestDatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LLMGW_TEST_",
        env_file=REPO_ROOT / ".env",
        extra="ignore",
        hide_input_in_errors=True,
    )
    database_url: SecretStr
    migration_database_url: SecretStr


@dataclass(frozen=True)
class PgUrls:
    runtime: str
    migration: str


def _describe(url: str) -> str:
    try:
        p = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        return "(unparseable URL)"
    return f"{p.get('user')}@{p.get('host')}:{p.get('port', 5432)}/{p.get('dbname')}"


def alembic_config(url: str) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.attributes["url"] = url
    return cfg


TEST_DATABASE = "llm_gateway_test"
RUNTIME_ROLE = "llm_gateway_app"
MIGRATION_ROLE = "llm_gateway_migrator"


class WrongTestTarget(Exception):
    """The configured connections do not point at the dedicated test database."""


@dataclass(frozen=True)
class ConnectionFacts:
    """What a live connection reports about itself (never read from the DSN)."""

    database: str  # current_database()
    user: str  # current_user
    server_id: str  # pg_control_system().system_identifier: unique per PostgreSQL cluster


def verify_test_database_identity(runtime: ConnectionFacts, migration: ConnectionFacts) -> None:
    """Raise WrongTestTarget unless both connections are the expected roles on the same
    cluster and on the dedicated test database. Messages contain no credentials."""
    problems = []
    for label, facts in (("runtime", runtime), ("migration", migration)):
        if facts.database != TEST_DATABASE:
            problems.append(f"{label} connection is on database {facts.database!r}")
    if runtime.user != RUNTIME_ROLE:
        problems.append(f"runtime connection is authenticated as {runtime.user!r}")
    if migration.user != MIGRATION_ROLE:
        problems.append(f"migration connection is authenticated as {migration.user!r}")
    if runtime.server_id != migration.server_id:
        problems.append("runtime and migration connections are on different PostgreSQL servers")
    if problems:
        raise WrongTestTarget(
            f"Refusing to run integration tests (expected database {TEST_DATABASE!r}, roles "
            f"{RUNTIME_ROLE!r} / {MIGRATION_ROLE!r}, one server): " + "; ".join(problems)
        )


def _read_facts(conn: psycopg.Connection) -> ConnectionFacts:
    database, user = conn.execute("SELECT current_database(), current_user").fetchone()
    (server_id,) = conn.execute("SELECT system_identifier FROM pg_control_system()").fetchone()
    return ConnectionFacts(database, user, str(server_id))


def prepare_test_database(urls: PgUrls, connect=psycopg.connect, upgrade=command.upgrade) -> None:
    """Verify the target, and only then run Alembic. `connect` and `upgrade` are injectable
    so tests can prove a failed check never reaches Alembic."""
    facts = {}
    for label, url in (("runtime", urls.runtime), ("migration", urls.migration)):
        try:
            with connect(url, connect_timeout=3) as conn:
                facts[label] = _read_facts(conn)
        except psycopg.Error as exc:
            pytest.fail(
                f"PostgreSQL is not reachable as the {label} role at {_describe(url)} "
                f"({type(exc).__name__}). {START_HINT}",
                pytrace=False,
            )
    try:
        verify_test_database_identity(facts["runtime"], facts["migration"])
    except WrongTestTarget as exc:
        pytest.fail(str(exc), pytrace=False)
    upgrade(alembic_config(urls.migration), "head")


@pytest.fixture(scope="session")
def pg() -> PgUrls:
    try:
        s = _TestDatabaseSettings()
    except ValidationError:
        pytest.fail(
            "PostgreSQL test settings missing: set LLMGW_TEST_DATABASE_URL and "
            f"LLMGW_TEST_MIGRATION_DATABASE_URL. {START_HINT}",
            pytrace=False,
        )
    urls = PgUrls(s.database_url.get_secret_value(), s.migration_database_url.get_secret_value())
    prepare_test_database(urls)
    return urls


@pytest.fixture
def runtime_conn(pg: PgUrls):
    with psycopg.connect(pg.runtime, connect_timeout=3) as conn:
        yield conn


@pytest.fixture
def migrator_conn(pg: PgUrls):
    with psycopg.connect(pg.migration, connect_timeout=3) as conn:
        yield conn
