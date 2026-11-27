"""auth.py without a database: a fake pool stands in for llm_gateway.api_keys.

Real-PostgreSQL behaviour (grants, search_path, the HTTP routes) is covered in
tests/integration/. Hashing here uses a cheap Argon2 profile so the tests stay fast.
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from argon2 import PasswordHasher
from pydantic import ValidationError
from structlog.testing import capture_logs

from llm_gateway.auth import (
    AuthUnavailable,
    Authenticator,
    Principal,
    Unauthenticated,
    generate_key,
    parse_authorization,
)
from llm_gateway.config import Settings, load_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


# --------------------------------------------------------------------------- fakes


class _Cursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, pool):
        self._pool = pool

    async def execute(self, _sql, params):
        self._pool.lookups.append(params[0])
        if self._pool.error is not None:
            raise self._pool.error
        return _Cursor(self._pool.rows.get(params[0]))


class FakePool:
    """Quacks like AsyncConnectionPool for the one query auth.py runs."""

    def __init__(self, rows=None, error=None):
        self.rows = rows or {}
        self.error = error
        self.lookups: list[str] = []

    @asynccontextmanager
    async def connection(self):
        yield _Conn(self)


@pytest.fixture
def config(repo_config_dir):
    return load_config(repo_config_dir)


@pytest.fixture
def app_and_tenant(config):
    return next(iter(config.app_to_tenant.items()))


def _stored(app_id, tenant_id, key, revoked_at=None):
    """A key_id -> row entry as llm_gateway.api_keys would return it."""
    return {key.key_id: (app_id, tenant_id, key.secret_hash, revoked_at)}


def _auth(config, pool, concurrency=2):
    return Authenticator(pool, config, concurrency, hasher=FAST)


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- parsing

VALID_ID = "abcdefghijklmnop"
VALID_SECRET = "A" * 43
VALID = f"Bearer lgw_{VALID_ID}_{VALID_SECRET}"


def test_parse_valid_header():
    assert parse_authorization(VALID) == (VALID_ID, VALID_SECRET)


def test_secret_may_contain_underscore_and_dash():
    secret = "a_b-" * 10 + "abc"  # 43 characters
    assert parse_authorization(f"Bearer lgw_{VALID_ID}_{secret}") == (VALID_ID, secret)


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        VALID.replace("Bearer ", ""),  # no scheme
        VALID.replace("Bearer", "Basic"),
        VALID.replace("Bearer ", "bearer "),  # the scheme is matched case-sensitively
        VALID.replace(VALID_ID, VALID_ID + "q"),  # 17-character key_id
        VALID + "\n",
        VALID + " ",
        " " + VALID,
        VALID + "x",  # secret too long
        VALID[:-1],  # secret too short
        VALID.replace("lgw_", "xyz_"),
        VALID.replace(VALID_ID, VALID_ID.upper()),  # key_id alphabet is lowercase
        VALID.replace(VALID_ID, "abcdefghijklmn01"),  # 0 and 1 are not base32
        VALID.replace(VALID_ID, VALID_ID[:-1]),  # key_id too short
        f"Bearer lgw_{VALID_ID}_{VALID_SECRET}_extra",
        "Bearer " + "x" * 1000,  # oversized
    ],
)
def test_parse_rejects_malformed_headers(header):
    assert parse_authorization(header) is None


# --------------------------------------------------------------------------- key generation


def test_generated_key_round_trips_and_hash_is_argon2id():
    generated = generate_key(FAST)
    key_id, secret = parse_authorization(f"Bearer {generated.key}")
    assert key_id == generated.key_id
    assert generated.secret_hash.startswith("$argon2id$")
    assert secret not in generated.secret_hash
    assert FAST.verify(generated.secret_hash, secret)


def test_generated_keys_are_unique():
    assert generate_key(FAST).key != generate_key(FAST).key


def test_repr_of_generated_key_hides_key_and_hash():
    generated = generate_key(FAST)
    shown = repr(generated)
    assert generated.key not in shown
    assert generated.secret_hash not in shown


# --------------------------------------------------------------------------- authenticate


def test_valid_key_returns_principal_from_the_stored_row(config, app_and_tenant):
    app_id, tenant_id = app_and_tenant
    key = generate_key(FAST)
    auth = _auth(config, FakePool(_stored(app_id, tenant_id, key)))
    principal = _run(auth.authenticate(f"Bearer {key.key}"))
    assert principal == Principal(key.key_id, app_id, tenant_id)


def test_wrong_secret_is_rejected_by_the_hash_check(config, app_and_tenant, monkeypatch):
    app_id, tenant_id = app_and_tenant
    key = generate_key(FAST)
    other = generate_key(FAST)
    # Slice the prefix off: secrets can contain '_', so splitting on it can cut them short.
    other_secret = other.key[len(f"lgw_{other.key_id}_"):]
    assert len(other_secret) == 43
    wrong = f"Bearer lgw_{key.key_id}_{other_secret}"
    assert parse_authorization(wrong) is not None  # well-formed: it must reach the hash check

    auth = _auth(config, FakePool(_stored(app_id, tenant_id, key)))
    calls = []
    real = auth._verify_blocking
    monkeypatch.setattr(
        auth, "_verify_blocking", lambda h, s: calls.append(h) or real(h, s)
    )
    with capture_logs() as logs:
        with pytest.raises(Unauthenticated):
            _run(auth.authenticate(wrong))
    assert calls == [key.secret_hash]  # exactly one verify, against the stored hash
    assert logs == []  # a wrong secret is the normal failure: it must not look like corruption


def test_unknown_key_id_runs_exactly_one_verify_against_the_dummy_hash(
    config, monkeypatch
):
    pool = FakePool()
    auth = _auth(config, pool)
    calls = []
    real = auth._verify_blocking
    monkeypatch.setattr(
        auth, "_verify_blocking", lambda h, s: calls.append(h) or real(h, s)
    )
    with pytest.raises(Unauthenticated):
        _run(auth.authenticate(f"Bearer {generate_key(FAST).key}"))
    assert calls == [auth._dummy_hash]
    assert len(pool.lookups) == 1


@pytest.mark.parametrize("header", [None, "", "Bearer x", "Basic abc", VALID + "\n"])
def test_missing_or_malformed_header_skips_database_and_hashing(config, monkeypatch, header):
    pool = FakePool()
    auth = _auth(config, pool)
    calls = []
    monkeypatch.setattr(auth, "_verify_blocking", lambda h, s: calls.append(h) or False)
    with pytest.raises(Unauthenticated):
        _run(auth.authenticate(header))
    assert pool.lookups == []
    assert calls == []


def test_revoked_key_still_pays_a_real_verify_then_is_rejected(
    config, app_and_tenant, monkeypatch
):
    app_id, tenant_id = app_and_tenant
    key = generate_key(FAST)
    pool = FakePool(_stored(app_id, tenant_id, key, revoked_at=datetime.now(timezone.utc)))
    auth = _auth(config, pool)
    calls = []
    real = auth._verify_blocking
    monkeypatch.setattr(
        auth, "_verify_blocking", lambda h, s: calls.append(h) or real(h, s)
    )
    with pytest.raises(Unauthenticated):
        _run(auth.authenticate(f"Bearer {key.key}"))
    assert calls == [key.secret_hash]  # verified against the stored hash, not skipped


def test_key_of_an_application_moved_to_another_tenant_is_rejected(config, app_and_tenant):
    app_id, tenant_id = app_and_tenant
    key = generate_key(FAST)
    auth = _auth(config, FakePool(_stored(app_id, tenant_id + "-old", key)))
    with pytest.raises(Unauthenticated):
        _run(auth.authenticate(f"Bearer {key.key}"))


def test_key_of_an_application_no_longer_in_config_is_rejected(config):
    key = generate_key(FAST)
    auth = _auth(config, FakePool(_stored("removed-app", "demo-retail", key)))
    with pytest.raises(Unauthenticated):
        _run(auth.authenticate(f"Bearer {key.key}"))


def test_database_failure_fails_closed_and_logs_only_the_type(config, monkeypatch):
    pool = FakePool(error=ConnectionError("password=hunter2 host=secret-db"))
    auth = _auth(config, pool)
    calls = []
    monkeypatch.setattr(auth, "_verify_blocking", lambda h, s: calls.append(h) or False)
    with capture_logs() as logs:
        with pytest.raises(AuthUnavailable):
            _run(auth.authenticate(f"Bearer {generate_key(FAST).key}"))
    assert calls == []  # nothing is hashed when the lookup failed
    assert [e["event"] for e in logs] == ["auth_lookup_failed"]
    assert logs[0]["error_type"] == "ConnectionError"
    assert "hunter2" not in str(logs) and "secret-db" not in str(logs)


_GOOD_HASH = FAST.hash("x" * 43)


@pytest.mark.parametrize(
    ("corrupt", "error_type"),
    [
        ("$argon2id$not-a-real-hash", "VerificationError"),  # valid prefix, mangled
        (_GOOD_HASH[:-10], "VerificationError"),  # truncated real hash
        ("$bcrypt$abc", "InvalidHashError"),  # unknown prefix (the DB CHECK blocks this)
    ],
)
def test_corrupt_stored_hash_is_rejected_and_logged_without_key_or_hash(
    config, app_and_tenant, corrupt, error_type
):
    app_id, tenant_id = app_and_tenant
    key = generate_key(FAST)
    pool = FakePool({key.key_id: (app_id, tenant_id, corrupt, None)})
    auth = _auth(config, pool)
    with capture_logs() as logs:
        with pytest.raises(Unauthenticated):
            _run(auth.authenticate(f"Bearer {key.key}"))
    assert [e["event"] for e in logs] == ["auth_stored_hash_invalid"]
    assert logs[0]["error_type"] == error_type
    dumped = str(logs)
    assert key.key_id not in dumped and corrupt not in dumped


# --------------------------------------------------------------------------- concurrency


def test_semaphore_bounds_concurrent_verifications_to_the_limit(config, monkeypatch):
    limit = 2
    auth = _auth(config, FakePool(), concurrency=limit)
    lock = threading.Lock()
    both_in_flight = threading.Event()
    state = {"now": 0, "peak": 0, "calls": 0}

    def slow_verify(_hash, _secret):
        with lock:
            state["now"] += 1
            state["calls"] += 1
            state["peak"] = max(state["peak"], state["now"])
            if state["now"] >= limit:
                both_in_flight.set()
        both_in_flight.wait(timeout=2)  # lets the first caller wait for a second one
        time.sleep(0.02)
        with lock:
            state["now"] -= 1
        return False

    monkeypatch.setattr(auth, "_verify_blocking", slow_verify)

    async def burst():
        results = await asyncio.gather(
            *(auth.authenticate(f"Bearer {generate_key(FAST).key}") for _ in range(8)),
            return_exceptions=True,
        )
        assert all(isinstance(r, Unauthenticated) for r in results)

    _run(burst())
    assert state["calls"] == 8
    assert state["peak"] == limit  # reached the limit, never exceeded it


def test_default_auth_concurrency_is_two_and_bounded():
    kwargs = {"_env_file": None, "database_url": "postgresql://u:pw@127.0.0.1:1/none"}
    assert Settings(**kwargs).auth_concurrency == 2
    for bad in (0, 33):
        with pytest.raises(ValidationError):
            Settings(**kwargs, auth_concurrency=bad)
