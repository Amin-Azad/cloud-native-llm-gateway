"""Real-PostgreSQL fixtures. These tests FAIL (never skip) when PostgreSQL is unavailable.

Connection URLs come from LLMGW_TEST_DATABASE_URL (runtime role) and
LLMGW_TEST_MIGRATION_DATABASE_URL (migration role): real environment variables first,
the repo's .env as fallback. Error messages name user/host/port/database, never passwords.
"""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace

import psycopg
import pytest
from alembic import command
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from alembic.config import Config
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from llm_gateway.auth import generate_key
from llm_gateway.config import Settings
from llm_gateway.main import create_app
from llm_gateway.providers import MockProvider, ProviderRequest
from tests.conftest import REPO_ROOT
from tests.integration.ledger_support import counter_mismatches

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


# --------------------------------------------------------------------------- API keys

# Example applications from config/tenants/ (demo-retail allows two models, demo-docs one).
RETAIL_APP, RETAIL_TENANT = "product-description-example", "demo-retail"
DOCS_APP, DOCS_TENANT = "document-summary-example", "demo-docs"

# Cheap Argon2 parameters keep tests fast. Verification reads the parameters from the stored
# hash, so the gateway's own (default) hasher verifies these correctly.
FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


@pytest.fixture
def clean_api_keys(pg: PgUrls):
    """Empty the ledger tables and llm_gateway.api_keys before and after the test (test
    database only: `pg` has verified the target). Ledger rows go first: requests reference
    api_keys."""

    def wipe() -> None:
        with psycopg.connect(pg.migration, connect_timeout=3) as conn:
            conn.execute("DELETE FROM llm_gateway.requests")
            conn.execute("DELETE FROM llm_gateway.budget_periods")
            conn.execute("DELETE FROM llm_gateway.api_keys")

    wipe()
    yield
    wipe()


@pytest.fixture
def insert_key(pg: PgUrls, clean_api_keys):
    """Insert a key row as the migration role (the only role that may), return the key."""

    def _insert(app_id: str, tenant_id: str, revoked: bool = False):
        key = generate_key(FAST_HASHER)
        with psycopg.connect(pg.migration, connect_timeout=3) as conn:
            conn.execute(
                "INSERT INTO llm_gateway.api_keys "
                "(key_id, app_id, tenant_id, secret_hash, revoked_at) VALUES (%s, %s, %s, %s, %s)",
                (
                    key.key_id,
                    app_id,
                    tenant_id,
                    key.secret_hash,
                    datetime.now(timezone.utc) if revoked else None,
                ),
            )
        return key

    return _insert


class SpyProvider:
    """Wraps the mock provider and records every ProviderRequest it receives."""

    def __init__(self, behavior: str = "success") -> None:
        self.calls: list[ProviderRequest] = []
        self._inner = MockProvider(behavior)  # type: ignore[arg-type]

    async def generate(self, request: ProviderRequest):
        self.calls.append(request)
        return await self._inner.generate(request)


class FixedResultProvider:
    """Returns one scripted result (even a malformed one) and records every call."""

    def __init__(self, result) -> None:
        self.calls: list[ProviderRequest] = []
        self._result = result

    async def generate(self, request: ProviderRequest):
        self.calls.append(request)
        return self._result


@pytest.fixture
def make_gateway(pg: PgUrls, repo_config_dir, clean_api_keys):
    """Factory: the real app against the real test database, with the mock provider wrapped
    in a spy. `make_gateway("fail")` picks the mock behaviour; `make_gateway(provider=...)`
    injects any object with `generate` and `calls`. `repo_config_dir` is the repo's example
    config."""
    stack = ExitStack()
    made: list[SimpleNamespace] = []

    def _make(behavior: str = "success", provider=None):
        settings = Settings(_env_file=None, database_url=pg.runtime, config_dir=repo_config_dir)
        spy = provider if provider is not None else SpyProvider(behavior)
        app = create_app(settings, providers={"mock": spy})
        client = stack.enter_context(TestClient(app))
        gw = SimpleNamespace(
            app=app,
            client=client,
            spy=spy,
            config=app.state.gateway_config,
            check_invariants=True,  # a test that seeds counters by hand sets this to False
        )
        made.append(gw)
        return gw

    yield _make
    stack.close()  # lifespan shutdown drains pending ledger writes first
    # The accounting invariant after EVERY test that used a gateway: each counter equals the
    # sum of its rows. (Teardown runs before the table wipe of `clean_api_keys`.)
    if any(gw.check_invariants for gw in made):
        mismatches = counter_mismatches(pg)
        assert not mismatches, "ledger counters differ from their rows: " + "; ".join(mismatches)


@pytest.fixture
def gateway(make_gateway):
    return make_gateway()


@pytest.fixture
def run_admin(tmp_path, repo_config_dir):
    """Run `python -m llm_gateway.admin` as a subprocess in a clean environment.

    cwd is an empty temp directory, so the repo's real .env is never read, and the environment
    is built from scratch (no inherited LLMGW_* variables). PGOPTIONS forces an empty
    search_path for the connection, so an unqualified table name in admin.py would fail.
    """

    def _run(*args: str, database_url: str | None):
        env = {
            "PATH": os.environ["PATH"],
            "LLMGW_CONFIG_DIR": str(repo_config_dir),
            "PGOPTIONS": "-c search_path=public",
        }
        if database_url is not None:
            env["LLMGW_MIGRATION_DATABASE_URL"] = database_url
        return subprocess.run(
            [sys.executable, "-m", "llm_gateway.admin", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    return _run
