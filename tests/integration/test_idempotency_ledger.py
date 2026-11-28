"""Idempotency inside the ledger (ADR 0002): reserve's key handling, races on independent
connections, fail-closed paths, and the schema and role rules of migration 0004. Real
PostgreSQL; these tests fail, not skip, when it is unreachable.
"""

from __future__ import annotations

import asyncio
import time
import uuid

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from llm_gateway.idempotency import payload_hash
from llm_gateway.ledger import (
    BudgetExceeded,
    IdempotencyKeyReused,
    IdempotentReplay,
    Ledger,
    LedgerUnavailable,
    ReserveCommand,
    estimate_micro_usd,
)
from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT
from tests.integration.ledger_support import (
    CONFIG_LIMIT_MICRO_USD,
    IN_PRICE,
    OUT_PRICE,
    all_requests,
    counter_mismatches,
    counters,
    current_period,
    fetch_rows,
    previous_period,
    run_with_ledger,
    seed_keyed_request,
    seed_period,
    wait_event,
)

LIMIT = CONFIG_LIMIT_MICRO_USD[RETAIL_TENANT]
HASH_A = payload_hash("mock-small", "a", 256)
HASH_B = payload_hash("mock-small", "b", 256)
ESTIMATE = estimate_micro_usd(10, 20, IN_PRICE, OUT_PRICE)


def command(key, idem, digest, *, estimated=ESTIMATE, limit=LIMIT, request_id=None):
    return ReserveCommand(
        request_id=request_id or str(uuid.uuid4()),
        tenant_id=RETAIL_TENANT,
        app_id=RETAIL_APP,
        key_id=key.key_id,
        model="mock-small",
        provider="mock",
        pricing_version="mock-2026-11",
        input_price_micro_usd_per_1k=IN_PRICE,
        output_price_micro_usd_per_1k=OUT_PRICE,
        max_output_tokens=20,
        input_bytes=10,
        estimated_micro_usd=estimated,
        budget_limit_micro_usd=limit,
        worker_id="test",
        idempotency_key=idem,
        payload_hash=digest,
    )


def assert_consistent(pg) -> None:
    assert counter_mismatches(pg) == []


# --------------------------------------------------------------------------- reserve


def test_the_key_and_the_hash_are_set_together_or_not_at_all(insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    with pytest.raises(ValueError):
        command(key, "k", None)
    with pytest.raises(ValueError):
        command(key, None, HASH_A)


def test_a_first_reserve_stores_the_key_and_the_hash(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)

    async def scenario(ledger, _pool):
        return await ledger.reserve(command(key, "k1", HASH_A))

    res = run_with_ledger(pg, scenario)
    (row,) = all_requests(pg)
    assert str(row["id"]) == res.request_id
    assert (row["idempotency_key"], row["payload_hash"]) == ("k1", HASH_A)
    assert_consistent(pg)


def test_the_second_reserve_with_the_same_key_is_a_replay_that_writes_nothing(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)

    async def scenario(ledger, _pool):
        first = await ledger.reserve(command(key, "k1", HASH_A))
        with pytest.raises(IdempotentReplay) as info:
            await ledger.reserve(command(key, "k1", HASH_A))
        return first, info.value.record

    first, record = run_with_ledger(pg, scenario)
    assert record.request_id == first.request_id and record.state == "reserved"
    assert record.estimated_micro_usd == ESTIMATE and record.budget_period == first.budget_period
    assert len(all_requests(pg)) == 1
    assert counters(pg, RETAIL_TENANT)["reserved"] == ESTIMATE  # reserved once
    assert_consistent(pg)


@pytest.mark.parametrize("state", ["reserved", "settled", "released", "unknown"])
def test_a_different_hash_is_reused_in_every_state_and_wins_over_the_state(pg, insert_key, state):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key="k1", payload_hash=HASH_A, state=state,
    )  # fmt: skip

    async def scenario(ledger, _pool):
        with pytest.raises(IdempotencyKeyReused):
            await ledger.reserve(command(key, "k1", HASH_B))
        with pytest.raises(IdempotentReplay):  # the same hash is a replay in that state
            await ledger.reserve(command(key, "k1", HASH_A))

    run_with_ledger(pg, scenario)
    assert len(all_requests(pg)) == 1
    assert_consistent(pg)


def test_an_estimate_that_cannot_be_stored_still_lets_an_existing_key_replay(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key="k1", payload_hash=HASH_A, state="settled",
    )  # fmt: skip
    too_big = 2**63  # one past bigint: e.g. after a pricing change

    async def scenario(ledger, _pool):
        with pytest.raises(IdempotentReplay):  # not BudgetExceeded
            await ledger.reserve(command(key, "k1", HASH_A, estimated=too_big))
        with pytest.raises(IdempotencyKeyReused):
            await ledger.reserve(command(key, "k1", HASH_B, estimated=too_big))
        with pytest.raises(BudgetExceeded):  # control: a NEW key is rejected
            await ledger.reserve(command(key, "k2", HASH_A, estimated=too_big))
        with pytest.raises(BudgetExceeded):  # and so is an unkeyed request
            await ledger.reserve(command(key, None, None, estimated=too_big))

    run_with_ledger(pg, scenario)
    assert len(all_requests(pg)) == 1
    assert_consistent(pg)


def test_a_rejection_after_the_insert_rolls_the_row_back_and_frees_the_key(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_period(pg, RETAIL_TENANT, current_period(pg), settled=LIMIT)  # nothing fits

    async def scenario(ledger, _pool):
        with pytest.raises(BudgetExceeded):
            await ledger.reserve(command(key, "k1", HASH_A))

    run_with_ledger(pg, scenario)
    assert all_requests(pg) == []  # the INSERT was rolled back with the rejection


def test_two_reserves_with_one_key_on_independent_connections_make_one_row(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)

    async def scenario(ledger, _pool):
        outcomes = []
        for i in range(25):  # 25 independent races
            pair = await asyncio.wait_for(
                asyncio.gather(
                    ledger.reserve(command(key, f"race-{i}", HASH_A)),
                    ledger.reserve(command(key, f"race-{i}", HASH_A)),
                    return_exceptions=True,
                ),
                timeout=20,
            )
            outcomes.append(pair)
        return outcomes

    for pair in run_with_ledger(pg, scenario, max_size=4):
        kinds = sorted(type(r).__name__ for r in pair)
        assert kinds == ["IdempotentReplay", "Reservation"], kinds
        winner = next(r for r in pair if not isinstance(r, Exception))
        loser = next(r for r in pair if isinstance(r, Exception))
        assert loser.record.request_id == winner.request_id and loser.record.state == "reserved"
    assert len(all_requests(pg)) == 25
    assert counters(pg, RETAIL_TENANT)["reserved"] == 25 * ESTIMATE
    assert_consistent(pg)


# --------------------------------------------------------------------------- waiting on a key


async def _hold_key(pg, key, idem, digest, period, then):
    """Another session inserts the key in `period` (an earlier month: a different period lock)
    and keeps its transaction open. Returns (connection, finish) where finish() runs `then`."""
    conn = await psycopg.AsyncConnection.connect(pg.migration, connect_timeout=5)
    await conn.execute(
        "INSERT INTO llm_gateway.requests (id, tenant_id, app_id, key_id, model, provider, "
        "pricing_version, input_price_micro_usd_per_1k, output_price_micro_usd_per_1k, "
        "budget_period, max_output_tokens, input_bytes, state, estimated_micro_usd, worker_id, "
        "idempotency_key, payload_hash) VALUES (%s, %s, %s, %s, 'mock-small', 'mock', "
        "'mock-2026-11', 500, 1500, %s, 10, 10, 'reserved', %s, 'holder', %s, %s)",
        (uuid.uuid4(), RETAIL_TENANT, RETAIL_APP, key.key_id, period, ESTIMATE, idem, digest),
    )
    await conn.execute(
        "UPDATE llm_gateway.budget_periods SET reserved_micro_usd = reserved_micro_usd + %s "
        "WHERE tenant_id = %s AND period_start = %s",
        (ESTIMATE, RETAIL_TENANT, period),
    )
    return conn


async def _wait_until_blocked_by(pg, holder, seconds: float = 10) -> None:
    """Return once some backend is waiting on a lock held by `holder` (observed through
    pg_blocking_pids on a separate runtime-role connection), or fail after `seconds`. This
    replaces a fixed sleep: it proves the reserve IS blocked, and it returns as soon as it is."""
    cur = await holder.execute("SELECT pg_backend_pid()")
    (holder_pid,) = await cur.fetchone()
    async with await psycopg.AsyncConnection.connect(
        pg.runtime, connect_timeout=5, autocommit=True
    ) as watcher:
        deadline = time.monotonic() + seconds
        while True:
            cur = await watcher.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (holder_pid,),
            )
            if (await cur.fetchone())[0] >= 1:
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"no backend became blocked by the holder in {seconds}s")
            await asyncio.sleep(0.02)


def test_a_reserve_waits_for_a_key_held_by_an_open_transaction_then_replays_it(pg, insert_key):
    """Across a month boundary the two requests lock different period rows, so only the unique
    constraint can serialize them: the second INSERT must wait for the first's COMMIT."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    old = previous_period(pg)
    seed_period(pg, RETAIL_TENANT, old)

    async def scenario(ledger, _pool):
        holder = await _hold_key(pg, key, "k1", HASH_A, old, None)
        try:
            task = asyncio.ensure_future(ledger.reserve(command(key, "k1", HASH_A)))
            await _wait_until_blocked_by(pg, holder)
            assert not task.done(), "the reserve did not wait for the open transaction"
            await holder.commit()
            with pytest.raises(IdempotentReplay) as info:
                await asyncio.wait_for(task, timeout=10)
            return info.value.record
        finally:
            await holder.close()

    record = run_with_ledger(pg, scenario)
    assert record.state == "reserved" and record.budget_period == old
    assert len(all_requests(pg)) == 1
    assert_consistent(pg)


def test_a_reserve_waiting_on_a_key_proceeds_if_the_holder_rolls_back(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    old = previous_period(pg)
    seed_period(pg, RETAIL_TENANT, old)

    async def scenario(ledger, _pool):
        holder = await _hold_key(pg, key, "k1", HASH_A, old, None)
        try:
            task = asyncio.ensure_future(ledger.reserve(command(key, "k1", HASH_A)))
            await _wait_until_blocked_by(pg, holder)
            assert not task.done(), "the reserve did not wait for the open transaction"
            await holder.rollback()
            return await asyncio.wait_for(task, timeout=10)
        finally:
            await holder.close()

    res = run_with_ledger(pg, scenario)
    (row,) = all_requests(pg)
    assert str(row["id"]) == res.request_id and row["budget_period"] == current_period(pg)
    assert_consistent(pg)


def test_the_different_hash_wait_ends_in_reused_whatever_the_holders_state(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    old = previous_period(pg)
    seed_period(pg, RETAIL_TENANT, old)

    async def scenario(ledger, _pool):
        holder = await _hold_key(pg, key, "k1", HASH_A, old, None)
        try:
            task = asyncio.ensure_future(ledger.reserve(command(key, "k1", HASH_B)))
            await _wait_until_blocked_by(pg, holder)
            assert not task.done()
            await holder.commit()
            with pytest.raises(IdempotencyKeyReused):  # the holder is still `reserved`
                await asyncio.wait_for(task, timeout=10)
        finally:
            await holder.close()

    run_with_ledger(pg, scenario)
    assert len(all_requests(pg)) == 1
    assert_consistent(pg)


# --------------------------------------------------------------------------- fail closed


def test_a_reserve_transaction_that_is_not_read_committed_fails_closed(pg, insert_key, log_stream):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)

    async def scenario(_ledger, _pool):
        rr_pool = AsyncConnectionPool(
            pg.runtime, min_size=1, max_size=2, open=False,
            kwargs={"connect_timeout": 3, "options": "-c default_transaction_isolation=repeatable\\ read"},
        )  # fmt: skip
        await rr_pool.open(wait=True, timeout=10)
        try:
            rr = Ledger(rr_pool)
            await rr.reserve(command(key, "k1", HASH_A))  # a first reserve has nothing to read
            with pytest.raises(LedgerUnavailable) as info:  # the duplicate read cannot be trusted
                await rr.reserve(command(key, "k1", HASH_A))
            assert info.value.commit_ambiguous is False
        finally:
            await rr_pool.close()

    run_with_ledger(pg, scenario)
    assert "reserve_isolation_unexpected" in log_stream.getvalue()
    assert len(all_requests(pg)) == 1 and counters(pg, RETAIL_TENANT)["reserved"] == ESTIMATE
    assert_consistent(pg)


class _EmptyCursor:
    async def fetchone(self):
        return None


class _HidingConnection:
    """Proxies a real connection but answers the duplicate-key read with no row."""

    def __init__(self, conn):
        self._conn = conn

    async def execute(self, sql, *args, **kwargs):
        if "payload_hash FROM" in str(sql):
            return _EmptyCursor()
        return await self._conn.execute(sql, *args, **kwargs)

    async def commit(self):
        return await self._conn.commit()

    async def rollback(self):
        return await self._conn.rollback()


class _HidingPool:
    def __init__(self, real):
        self._real = real

    def connection(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def cm():
            async with self._real.connection() as conn:
                yield _HidingConnection(conn)

        return cm()


def test_a_conflict_whose_row_cannot_be_read_is_503_not_a_reservation(pg, insert_key, log_stream):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key="k1", payload_hash=HASH_A, state="settled",
    )  # fmt: skip

    async def scenario(_ledger, pool):
        hidden = Ledger(_HidingPool(pool))
        with pytest.raises(LedgerUnavailable) as info:
            await hidden.reserve(command(key, "k1", HASH_A))
        assert info.value.commit_ambiguous is False
        with pytest.raises(LedgerUnavailable):  # also with a hash that differs
            await hidden.reserve(command(key, "k1", HASH_B))

    before = fetch_rows(pg, "SELECT count(*) FROM llm_gateway.requests")
    run_with_ledger(pg, scenario)
    assert fetch_rows(pg, "SELECT count(*) FROM llm_gateway.requests") == before
    assert "idempotency_conflict_row_missing" in log_stream.getvalue()
    assert_consistent(pg)


# --------------------------------------------------------------------------- schema and roles


def _insert(conn, key, *, idem, digest, tenant=RETAIL_TENANT):
    conn.execute(
        "INSERT INTO llm_gateway.requests (id, tenant_id, app_id, key_id, model, provider, "
        "pricing_version, input_price_micro_usd_per_1k, output_price_micro_usd_per_1k, "
        "budget_period, max_output_tokens, input_bytes, state, estimated_micro_usd, worker_id, "
        "idempotency_key, payload_hash) VALUES (%s, %s, %s, %s, 'mock-small', 'mock', 'v', 1, 1, "
        "%s, 10, 10, 'reserved', 5, 'seed', %s, %s)",
        (uuid.uuid4(), tenant, RETAIL_APP, key.key_id, current_period_of(conn), idem, digest),
    )


def current_period_of(conn):
    return conn.execute("SELECT date_trunc('month', now() AT TIME ZONE 'UTC')::date").fetchone()[0]


@pytest.fixture
def migrator_with_period(pg, insert_key, migrator_conn):
    """An open migrator transaction that inserts rows. It is rolled back BEFORE the table wipe
    of `clean_api_keys` runs (that fixture was set up first, so it is torn down last); an open
    transaction would otherwise hold locks the wipe waits for."""
    seed_period(pg, RETAIL_TENANT, current_period(pg))
    seed_period(pg, "demo-docs", current_period(pg))
    yield migrator_conn
    migrator_conn.rollback()


@pytest.mark.parametrize(
    ("idem", "digest"),
    [
        ("", HASH_A),
        ("k" * 129, HASH_A),
        ("has space", HASH_A),
        ("tab\t", HASH_A),
        ("héllo", HASH_A),
        ("k", HASH_A.upper()),
        ("k", HASH_A[:-1]),
        ("k", HASH_A + "0"),
        ("k", "g" * 64),
        ("k", None),  # a key without a hash
        (None, HASH_A),  # a hash without a key
    ],
    ids=[
        "empty key", "129 chars", "space", "tab", "non-ASCII", "uppercase hash", "63 hex",
        "65 hex", "non-hex", "key without hash", "hash without key",
    ],
)
def test_the_checks_reject_every_invalid_key_and_hash_combination(
    migrator_with_period, insert_key, idem, digest
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(migrator_with_period, key, idem=idem, digest=digest)


def test_valid_combinations_are_accepted(migrator_with_period, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    conn = migrator_with_period
    _insert(conn, key, idem=None, digest=None)
    _insert(conn, key, idem=None, digest=None)  # NULL keys never conflict
    _insert(conn, key, idem="k" * 128, digest=HASH_A)
    _insert(conn, key, idem="!~", digest=HASH_B)


def test_the_key_is_unique_per_tenant_not_globally(migrator_with_period, insert_key):
    retail, docs = insert_key(RETAIL_APP, RETAIL_TENANT), insert_key("document-summary-example", "demo-docs")
    conn = migrator_with_period
    _insert(conn, retail, idem="k1", digest=HASH_A)
    _insert(conn, docs, idem="k1", digest=HASH_A, tenant="demo-docs")  # same text, other tenant
    with pytest.raises(psycopg.errors.UniqueViolation):
        _insert(conn, retail, idem="k1", digest=HASH_B)


def test_the_runtime_role_can_read_and_insert_but_not_update_the_idempotency_columns(
    migrator_conn, runtime_conn, pg, insert_key
):
    for col in ("idempotency_key", "payload_hash"):
        priv = {
            p: migrator_conn.execute(
                "SELECT has_column_privilege('llm_gateway_app', 'llm_gateway.requests', %s, %s)",
                (col, p),
            ).fetchone()[0]
            for p in ("SELECT", "INSERT", "UPDATE")
        }
        assert priv == {"SELECT": True, "INSERT": True, "UPDATE": False}, (col, priv)

    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg), idem_key="k1", payload_hash=HASH_A
    )
    for column, value in (("idempotency_key", "other"), ("payload_hash", HASH_B)):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            runtime_conn.execute(f"UPDATE llm_gateway.requests SET {column} = %s", (value,))
        runtime_conn.rollback()
    assert fetch_rows(pg, "SELECT idempotency_key, payload_hash FROM llm_gateway.requests") == [
        ("k1", HASH_A)
    ]
