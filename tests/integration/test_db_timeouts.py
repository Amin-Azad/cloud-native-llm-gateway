"""F2: lock and statement waits on the runtime role's connections are bounded. Real PostgreSQL.

What is and is not shown here
- The configured `lock_timeout` / `statement_timeout` are applied to every runtime pool
  connection (first, additional, replacement) and survive a timed-out transaction.
- A reserve blocked behind a held budget-period row lock ends as 503 `ledger_unavailable` with
  no provider call and nothing written; the gateway recovers when the blocker releases.
- A settle blocked for all of its attempts ends as `cost.state="unconfirmed"` with the row still
  `reserved` and the reservation still counted (nothing refunded, no second provider call).
- These are per-lock and per-statement bounds. They are NOT a request deadline, and they do not
  make tenants independent: see `test_an_unrelated_tenant_...` for the one thing it shows.

Mechanics (everything is bounded and cleaned up even when an assertion fails)
- The blocker is an independent migration-role connection holding `SELECT ... FOR UPDATE` on the
  period row. Blocking is confirmed from PostgreSQL (`pg_blocking_pids`, `pg_locks`), never by
  sleeping, and backends are matched by database + role + "blocked by this exact holder pid",
  never by application_name (the development stack uses the same name).
- Gateways are real processes (`Gateways`); the provider is the deterministic test provider whose
  call log counts executions and whose release file gates completion.
- Timing assertions use a lower bound taken from the configured timeout (slightly relaxed) and
  a generous upper bound, never an exact time.
- Each rig has a watchdog timer that kills its gateway and closes the blocker, and every HTTP
  call has its own client timeout, so no worker thread or process can outlive the test.
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx
import psycopg
import pytest
from psycopg import errors
from psycopg.pq import TransactionStatus

from llm_gateway.config import Settings
from llm_gateway.db import Database
from llm_gateway.ledger import SETTLE_ATTEMPTS
from tests.conftest import REPO_ROOT
from tests.integration.conftest import (
    DOCS_APP,
    DOCS_TENANT,
    RETAIL_APP,
    RETAIL_TENANT,
    RUNTIME_ROLE,
    TEST_DATABASE,
)
from tests.integration.gateway_harness import Gateways
from tests.integration.ledger_support import (
    all_requests,
    counter_mismatches,
    counters,
    current_period,
    seed_period,
)

HTTP_TIMEOUT = 40  # per HTTP call; the worker thread ends by itself
WATCHDOG_SECONDS = 90  # kills the rig's gateway and blocker if a test is still running
EVIDENCE_SECONDS = 10  # how long to wait for PostgreSQL to show the expected blocking
ASYNC_DEADLINE = 60  # the in-process pool tests

MS_OF = "(extract(epoch FROM current_setting('{}')::interval) * 1000)::int"
SETTINGS_SQL = f"SELECT {MS_OF.format('lock_timeout')}, {MS_OF.format('statement_timeout')}"

# Backends blocked by exactly this holder, in the test database, as the runtime role.
BLOCKED_BY_SQL = """
SELECT a.pid, a.xact_start, a.wait_event_type
FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid AND NOT l.granted
WHERE a.datname = %s AND a.usename = %s AND %s = ANY(pg_blocking_pids(a.pid))
"""
HOLDS_LOCK_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND locktype = 'transactionid' "
    "AND granted)"
)
PERIOD_LOCK_SQL = (
    "SELECT 1 FROM llm_gateway.budget_periods WHERE tenant_id = %s AND period_start = %s "
    "FOR UPDATE"
)


def post(url: str, key, idem: str | None, text: str, model: str = "mock-small") -> dict:
    headers = {"Authorization": f"Bearer {key.key}"}
    if idem:
        headers["Idempotency-Key"] = idem
    started = time.monotonic()
    with httpx.Client(timeout=HTTP_TIMEOUT) as client:
        resp = client.post(
            f"{url}/v1/generate", json={"model": model, "input": text}, headers=headers
        )
    try:
        body = resp.json()
    except ValueError:
        body = {}
    return {"status": resp.status_code, "seconds": time.monotonic() - started, "body": body}


def code_of(result: dict) -> str | None:
    error = result["body"].get("error")
    return error.get("code") if isinstance(error, dict) else None


class Rig:
    """One gateway process, a watcher connection, an optional blocker and an HTTP worker pool.
    `close()` is safe at any point and returns a list of problems (empty = clean)."""

    def __init__(self, pg, tmp_path, env: dict[str, str], *, gate: bool = False) -> None:
        self.pg = pg
        self.gws = Gateways(pg, tmp_path, count=1, extra_env=env)
        if not gate:  # gate=True: the provider waits until `release_provider()`
            self.gws.release.write_text("go")
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="f2t")
        self.futures: list[Future] = []
        self.holder: psycopg.Connection | None = None
        self.watcher: psycopg.Connection | None = None
        # Serialises the watchdog callback and normal teardown over the blocker and the gateway.
        self._release_lock = threading.Lock()
        self._watchdog = threading.Timer(WATCHDOG_SECONDS, self._kill)
        self._watchdog.daemon = True

    # ---- lifecycle -----------------------------------------------------------------------

    def start(self) -> None:
        self._watchdog.start()
        self.gws.start()
        self.gws.wait_ready()
        self.watcher = psycopg.connect(self.pg.runtime, connect_timeout=5, autocommit=True)

    def _release_resources(self, *, rollback: bool) -> list[str]:
        """Free the blocker and stop the gateway. Idempotent, and serialised by a lock so the
        watchdog callback and normal teardown can never act on them at the same time: whichever
        runs second finds the blocker closed and the processes already reaped.

        Normal teardown rolls the blocker back explicitly. The watchdog only closes it: it runs
        on another thread, and a rollback there could wait behind a statement the test thread
        is still executing on that connection."""
        problems: list[str] = []
        with self._release_lock:
            holder = self.holder
            if holder is not None and not holder.closed:
                if rollback:
                    try:
                        holder.rollback()
                    except Exception as exc:  # noqa: BLE001
                        problems.append(f"blocker rollback: {type(exc).__name__}")
                try:
                    holder.close()
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"blocker close: {type(exc).__name__}")
            try:
                self.gws.close()  # kills and reaps every process; safe to repeat
            except Exception as exc:  # noqa: BLE001
                problems.append(f"gateway close: {type(exc).__name__}")
        return problems

    def _kill(self) -> None:  # the watchdog callback
        self._release_resources(rollback=False)

    def close(self) -> list[str]:
        """Bounded teardown that runs every step even if an earlier one fails."""
        problems: list[str] = []
        try:
            self._watchdog.cancel()  # stops a callback that has not started yet...
            if self._watchdog.is_alive():  # ...and waits for one that is already running
                self._watchdog.join(timeout=20)
                if self._watchdog.is_alive():
                    problems.append("watchdog callback still running")
            problems += self._release_resources(rollback=True)
            # The gateway is gone, so a worker still waiting on it fails fast.
            _done, not_done = wait(self.futures, timeout=15)
            if not_done:
                problems.append(f"{len(not_done)} HTTP worker(s) did not finish")
            self.executor.shutdown(wait=not not_done, cancel_futures=True)
            problems += [
                f"gateway still running: pid {p.pid}"
                for p, *_ in self.gws.procs
                if p.poll() is None
            ]
            problems += [
                f"worker thread alive: {t.name}"
                for t in threading.enumerate()
                if t.name.startswith("f2t") and t.is_alive()
            ]
        finally:
            if self.watcher is not None:  # closed even if a step above raised
                try:
                    self.watcher.close()
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"watcher close: {type(exc).__name__}")
        return problems

    # ---- requests ------------------------------------------------------------------------

    def send(self, key, idem: str | None, text: str, model: str = "mock-small") -> Future:
        fut = self.executor.submit(post, self.gws.urls[0], key, idem, text, model)
        self.futures.append(fut)
        return fut

    def release_provider(self) -> None:
        self.gws.release.write_text("go")

    # ---- the blocker ---------------------------------------------------------------------

    def hold(self, tenant: str, period) -> int:
        """Take the tenant's period row lock on an independent connection; return its pid."""
        self.holder = psycopg.connect(
            self.pg.migration, connect_timeout=5, options="-c lock_timeout=5000"
        )
        self.holder.execute(PERIOD_LOCK_SQL, (tenant, period))  # returns only once acquired
        (pid,) = self.holder.execute("SELECT pg_backend_pid()").fetchone()
        assert self.holds(pid), "the blocker does not show a granted transaction lock"
        return pid

    def holds(self, holder_pid: int) -> bool:
        return self.watcher.execute(HOLDS_LOCK_SQL, (holder_pid,)).fetchone()[0]

    def release_blocker(self) -> None:
        self.holder.rollback()  # explicit, not by closing the connection

    def blocked_rows(self, holder_pid: int) -> list[tuple]:
        return self.watcher.execute(
            BLOCKED_BY_SQL, (TEST_DATABASE, RUNTIME_ROLE, holder_pid)
        ).fetchall()

    def wait_blocked(self, holder_pid: int, answered: Future) -> tuple:
        deadline = time.monotonic() + EVIDENCE_SECONDS
        while True:
            rows = self.blocked_rows(holder_pid)
            if rows:
                assert rows[0][2] == "Lock", rows
                return rows[0]
            assert not answered.done(), f"answered before any lock evidence: {answered.result()}"
            assert time.monotonic() < deadline, "PostgreSQL never showed the gateway blocked"
            time.sleep(0.02)

    def log_text(self) -> str:
        out = []
        for _proc, out_path, err_path, _port in self.gws.procs:
            out += [out_path.read_text(errors="replace"), err_path.read_text(errors="replace")]
        return "\n".join(out)


@pytest.fixture
def make_rig(pg, tmp_path, clean_api_keys):
    rigs: list[Rig] = []

    def _make(env: dict[str, str], *, gate: bool = False) -> Rig:
        rig = Rig(pg, tmp_path, env, gate=gate)
        rigs.append(rig)
        return rig

    yield _make
    problems: list[str] = []
    for rig in rigs:  # also after a failed test; one rig failing to close never skips another
        try:
            problems += rig.close()
        except Exception as exc:  # noqa: BLE001
            problems.append(f"rig close raised {type(exc).__name__}")
    assert not problems, problems


SHORT = {"LLMGW_DB_LOCK_TIMEOUT_MS": "1000", "LLMGW_DB_STATEMENT_TIMEOUT_MS": "5000"}


# --------------------------------------------------------------------------- gateway process


def test_a_reserve_blocked_by_a_held_budget_lock_ends_as_503_with_nothing_written(
    pg, insert_key, make_rig
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    seed_period(pg, RETAIL_TENANT, period)
    before = counters(pg, RETAIL_TENANT, period)
    rig = make_rig(SHORT)
    rig.start()

    holder_pid = rig.hold(RETAIL_TENANT, period)
    blocked = rig.send(key, "f2-reserve-key", "blocked request")
    rig.wait_blocked(holder_pid, blocked)  # PostgreSQL shows the gateway waiting on the holder
    result = blocked.result(timeout=30)

    assert rig.holds(holder_pid), "the blocker must still be held when the timeout response arrives"
    assert (result["status"], code_of(result)) == (503, "ledger_unavailable")
    assert 0.9 <= result["seconds"] <= 15  # lower bound: lock_timeout 1000 ms; upper: generous
    assert rig.gws.calls() == 0, "a provider call happened without a confirmed reservation"
    assert all_requests(pg) == [], "an orphaned request row exists"
    assert counters(pg, RETAIL_TENANT, period) == before

    # Recovery after an EXPLICIT rollback of the blocker; the same key is still usable because
    # the failed reserve stored nothing.
    rig.release_blocker()
    ok = rig.send(key, "f2-reserve-key", "blocked request").result(timeout=30)
    assert ok["status"] == 200 and ok["body"]["outcome"] == "succeeded", ok
    assert rig.gws.calls() == 1
    replay = rig.send(key, "f2-reserve-key", "blocked request").result(timeout=30)
    assert replay["status"] == 200 and replay["body"]["replayed"] is True
    assert replay["body"]["request_id"] == ok["body"]["request_id"]
    assert rig.gws.calls() == 1, "the replay called the provider again"
    assert counter_mismatches(pg) == []


def test_a_settle_blocked_through_every_attempt_stays_reserved_and_unconfirmed(
    pg, insert_key, make_rig
):
    """The provider runs once, then the period lock is taken and held across ALL settle
    attempts. Expected, exactly: 200 with cost.state "unconfirmed"; the row `reserved`; the
    counters still holding the original estimate; no refund; no second provider call."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    seed_period(pg, RETAIL_TENANT, period)
    rig = make_rig(SHORT, gate=True)
    rig.start()

    pending = rig.send(key, "f2-settle-key", "settle contention")
    rig.gws.wait_until("the provider call", lambda: rig.gws.calls() == 1, 20)
    (row,) = all_requests(pg)  # the reservation is committed: the provider is inside its call
    assert row["state"] == "reserved"
    estimate = row["estimated_micro_usd"]
    assert estimate > 0 and counters(pg, RETAIL_TENANT, period)["reserved"] == estimate

    holder_pid = rig.hold(RETAIL_TENANT, period)  # after the reservation, before settlement
    rig.release_provider()  # the provider completes (it has been called exactly once)

    # While the answer is pending, record every distinct transaction PostgreSQL shows blocked by
    # the holder: one per settle attempt (read-backs are plain reads and are not blocked).
    transactions: set[tuple] = set()
    deadline = time.monotonic() + 40
    while not pending.done():
        transactions.update((pid, started) for pid, started, _ in rig.blocked_rows(holder_pid))
        assert time.monotonic() < deadline, "no answer within 40 s"
        time.sleep(0.05)
    result = pending.result(timeout=5)

    assert rig.holds(holder_pid), "the blocker must be held when the answer arrives"
    assert len(transactions) == SETTLE_ATTEMPTS, transactions
    log = rig.log_text()
    assert log.count("settle_attempt_failed") == SETTLE_ATTEMPTS
    assert log.count("settle_unconfirmed") == 1

    body = result["body"]
    assert result["status"] == 200 and body["outcome"] == "succeeded", result
    assert body["cost"]["state"] == "unconfirmed"
    assert body["cost"]["settled_micro_usd"] is None and body["cost"]["uncertain_micro_usd"] is None
    assert rig.gws.calls() == 1

    (row,) = all_requests(pg)
    assert row["state"] == "reserved" and row["settled_micro_usd"] is None
    assert row["uncertain_micro_usd"] is None and row["finished_at"] is None
    after = counters(pg, RETAIL_TENANT, period)
    assert (after["reserved"], after["settled"], after["uncertain"]) == (estimate, 0, 0)
    assert counter_mismatches(pg) == []

    rig.release_blocker()
    replay = rig.send(key, "f2-settle-key", "settle contention").result(timeout=30)
    assert (replay["status"], code_of(replay)) == (409, "request_in_progress")
    assert rig.gws.calls() == 1, "the replay called the provider again"
    fresh = rig.send(key, "f2-settle-key-2", "another request").result(timeout=30)
    assert fresh["status"] == 200 and fresh["body"]["cost"]["state"] == "settled"
    assert rig.gws.calls() == 2
    first = next(r for r in all_requests(pg) if r["idempotency_key"] == "f2-settle-key")
    assert first["state"] == "reserved", "the unconfirmed reservation must never be released"
    assert counter_mismatches(pg) == []


def test_an_unrelated_tenant_is_answered_while_another_tenants_row_is_locked(
    pg, insert_key, make_rig
):
    """Shows ONLY this: with a conflicting row lock on tenant A and free pool capacity, tenant
    B's request succeeds. It does not show availability isolation: a blocked tenant's requests
    each hold a pooled connection, and enough of them can exhaust the pool for everyone."""
    key_a = insert_key(RETAIL_APP, RETAIL_TENANT)
    key_b = insert_key(DOCS_APP, DOCS_TENANT)
    period = current_period(pg)
    seed_period(pg, RETAIL_TENANT, period)
    seed_period(pg, DOCS_TENANT, period)
    rig = make_rig({"LLMGW_DB_LOCK_TIMEOUT_MS": "5000", "LLMGW_DB_STATEMENT_TIMEOUT_MS": "10000"})
    rig.start()

    holder_pid = rig.hold(RETAIL_TENANT, period)
    a = rig.send(key_a, "f2-a", "tenant a")
    rig.wait_blocked(holder_pid, a)
    b = rig.send(key_b, "f2-b", "tenant b", "mock-small").result(timeout=30)
    assert b["status"] == 200 and b["body"]["outcome"] == "succeeded", b
    assert not a.done(), "A should still be waiting on its lock (5 s timeout)"
    assert rig.holds(holder_pid)

    rig.release_blocker()  # A's blocked reserve now proceeds
    assert a.result(timeout=30)["status"] == 200
    assert rig.gws.calls() == 2


# --------------------------------------------------------------------------- in-process pool


def make_db(
    pg, lock_ms: int, statement_ms: int, *, min_size: int = 1, max_size: int = 1, url: str | None = None
):
    settings = Settings(
        _env_file=None,
        database_url=url or pg.runtime,
        config_dir=REPO_ROOT / "config",
        db_lock_timeout_ms=lock_ms,
        db_statement_timeout_ms=statement_ms,
        db_pool_min_size=min_size,
        db_pool_max_size=max_size,
        db_pool_timeout_seconds=5,
    )
    return Database(settings)  # the same class the gateway process builds its pool with


def run_async(body):
    return asyncio.run(asyncio.wait_for(body(), ASYNC_DEADLINE))


async def settings_of(conn) -> tuple[int, int]:
    return await (await conn.execute(SETTINGS_SQL)).fetchone()


async def verify_test_backend(conn, pid: int) -> None:
    """Positive identification: this pid is in the test database, owned by the runtime role."""
    cur = await conn.execute("SELECT datname, usename FROM pg_stat_activity WHERE pid = %s", (pid,))
    assert await cur.fetchone() == (TEST_DATABASE, RUNTIME_ROLE), f"backend {pid} is not ours"


def test_the_settings_are_applied_to_initial_additional_and_replacement_connections(pg):
    async def body():
        db = make_db(pg, 1000, 5000, min_size=1, max_size=3)
        await db.pool.open(wait=True, timeout=10)
        try:
            # Three connections held at once: one initial, two created on demand.
            async with db.pool.connection() as c1, db.pool.connection() as c2, db.pool.connection() as c3:
                pids = {c.info.backend_pid for c in (c1, c2, c3)}
                assert len(pids) == 3
                for conn in (c1, c2, c3):
                    await verify_test_backend(c1, conn.info.backend_pid)
                    assert await settings_of(conn) == (1000, 5000)
        finally:
            await db.close()

        # Replacement: a pool of one; terminate that exact verified backend from outside.
        db = make_db(pg, 1000, 5000, min_size=1, max_size=1)
        await db.pool.open(wait=True, timeout=10)
        try:
            async with db.pool.connection() as conn:
                victim = conn.info.backend_pid
                await verify_test_backend(conn, victim)
                assert await settings_of(conn) == (1000, 5000)
            with psycopg.connect(pg.runtime, connect_timeout=5, autocommit=True) as killer:
                # Only this exact pid, and only after it was identified as the test pool's own.
                row = killer.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid = %s "
                    "AND datname = %s AND usename = %s",
                    (victim, TEST_DATABASE, RUNTIME_ROLE),
                ).fetchone()
                assert row == (True,)
            async with db.pool.connection() as conn:  # the broken connection is replaced
                assert conn.info.backend_pid != victim
                assert await settings_of(conn) == (1000, 5000)
        finally:
            await db.close()

    run_async(body)


def with_url_options(url: str, options: str) -> str:
    """The same URL plus an `options` query parameter, built with the standard library's URL
    helpers (percent-encoded). Never printed: the URL carries credentials."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    assert all(name != "options" for name, _ in query), "the test URL already has options"
    query.append(("options", options))
    return urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))


def test_timeouts_in_the_database_url_do_not_override_the_gateways_on_a_real_connection(pg):
    """Real PostgreSQL, not string construction: a URL that asks for `lock_timeout=0` and
    `statement_timeout=0` (both mean "no limit") plus an unrelated `work_mem=8MB`. The gateway's
    validated 1000 / 5000 ms must be what the server reports, and the unrelated option must
    still be applied (so the URL's options reach the server and are not dropped)."""
    url = with_url_options(
        pg.runtime, "-c lock_timeout=0 -c statement_timeout=0 -c work_mem=8MB"
    )

    async def body():
        db = make_db(pg, 1000, 5000, url=url)
        await db.pool.open(wait=True, timeout=10)
        try:
            async with db.pool.connection() as conn:
                await verify_test_backend(conn, conn.info.backend_pid)  # database + runtime role
                assert await settings_of(conn) == (1000, 5000)
                cur = await conn.execute(
                    "SELECT current_setting('work_mem'), current_database(), current_user"
                )
                assert await cur.fetchone() == ("8MB", TEST_DATABASE, RUNTIME_ROLE)
        finally:
            await db.close()

    run_async(body)


def test_a_statement_timeout_cancels_the_statement_and_leaves_a_clean_reusable_connection(pg):
    """`pg_sleep` takes no lock, so only statement_timeout (300 ms) can end it: SQLSTATE 57014,
    not the lock timeout's 55P03. The runtime role can execute pg_sleep (checked, nothing granted)."""

    async def body():
        db = make_db(pg, 100, 300, max_size=1)
        await db.pool.open(wait=True, timeout=10)
        seen: dict = {}
        try:
            with pytest.raises(errors.QueryCanceled):
                async with db.pool.connection() as conn:
                    seen["pid"] = conn.info.backend_pid
                    started = time.monotonic()
                    try:
                        await conn.execute("SELECT pg_sleep(5)")
                    except errors.QueryCanceled as exc:
                        seen["elapsed"] = time.monotonic() - started
                        seen["sqlstate"] = exc.sqlstate
                        seen["status"] = conn.info.transaction_status
                        raise
            assert seen["sqlstate"] == "57014"
            assert 0.25 <= seen["elapsed"] < 3, seen["elapsed"]  # ~300 ms, never the full 5 s
            assert seen["status"] == TransactionStatus.INERROR  # the transaction was aborted
            async with db.pool.connection() as conn:  # same single backend, reused
                assert conn.info.backend_pid == seen["pid"]
                assert conn.info.transaction_status == TransactionStatus.IDLE  # rolled back
                assert await settings_of(conn) == (100, 300)  # settings survived
                assert await (await conn.execute("SELECT 1")).fetchone() == (1,)
        finally:
            await db.close()

    run_async(body)


def test_a_lock_timeout_gives_55p03_then_the_connection_recovers_when_the_lock_is_released(
    pg, clean_api_keys
):
    period = current_period(pg)
    seed_period(pg, RETAIL_TENANT, period)
    holder = psycopg.connect(pg.migration, connect_timeout=5, options="-c lock_timeout=5000")
    try:
        holder.execute(PERIOD_LOCK_SQL, (RETAIL_TENANT, period))
        (holder_pid,) = holder.execute("SELECT pg_backend_pid()").fetchone()

        async def body():
            db = make_db(pg, 1000, 5000, min_size=2, max_size=2)
            await db.pool.open(wait=True, timeout=10)
            seen: dict = {}
            try:
                async with db.pool.connection() as observer:
                    with pytest.raises(errors.LockNotAvailable):
                        async with db.pool.connection() as conn:
                            seen["pid"] = conn.info.backend_pid
                            started = time.monotonic()
                            task = asyncio.ensure_future(
                                conn.execute(PERIOD_LOCK_SQL, (RETAIL_TENANT, period))
                            )
                            for _ in range(250):  # PostgreSQL itself must show who blocks whom
                                cur = await observer.execute(
                                    "SELECT %s = ANY(pg_blocking_pids(%s)), wait_event_type "
                                    "FROM pg_stat_activity WHERE pid = %s",
                                    (holder_pid, seen["pid"], seen["pid"]),
                                )
                                found = await cur.fetchone()
                                await observer.rollback()  # pg_stat_activity is cached per transaction
                                if found == (True, "Lock"):
                                    seen["blocked_by_holder"] = True
                                    break
                                await asyncio.sleep(0.02)
                            try:
                                await task
                            except errors.LockNotAvailable as exc:
                                seen["elapsed"] = time.monotonic() - started
                                seen["sqlstate"] = exc.sqlstate
                                seen["status"] = conn.info.transaction_status
                                raise
                    assert seen["blocked_by_holder"] is True
                    assert seen["sqlstate"] == "55P03"  # not 57014: the statement limit is 5 s
                    assert 0.9 <= seen["elapsed"] < 4, seen["elapsed"]
                    assert seen["status"] == TransactionStatus.INERROR
                    assert await asyncio.to_thread(
                        lambda: holder.execute(HOLDS_LOCK_SQL, (holder_pid,)).fetchone()[0]
                    ), "the blocker was not held when the timeout fired"

                    # The failed connection went back to the pool rolled back, with its settings.
                    async with db.pool.connection() as again:
                        # The same physical backend (the other one is held by `observer`), so
                        # this really is the connection that timed out, reused and not replaced.
                        assert again.info.backend_pid == seen["pid"]
                        assert again.info.transaction_status == TransactionStatus.IDLE
                        assert await settings_of(again) == (1000, 5000)

                    # Recovery: release the blocker explicitly; the same statement now succeeds.
                    await asyncio.to_thread(holder.rollback)
                    async with db.pool.connection() as conn:
                        cur = await conn.execute(PERIOD_LOCK_SQL, (RETAIL_TENANT, period))
                        assert await cur.fetchone() == (1,)
            finally:
                await db.close()

        run_async(body)
    finally:
        holder.rollback()
        holder.close()
