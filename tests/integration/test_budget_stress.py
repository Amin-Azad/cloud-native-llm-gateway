"""Budget stress test (Prompt 1.7): 50 parallel requests, two real gateway processes, real PostgreSQL.

Tenant A's budget is exactly 10 x E + E/2 (E = the deterministic per-request estimate), so at
most 10 reservations fit at once. The test provider blocks A's requests on a release file, so
all 10 accepted reservations are held at the same time:

  gated phase (deterministic): exactly 10 x 200 held + 40 x 402 budget_exceeded for A, while
  tenant B (a different input, not gated, large budget) is admitted and fully settled.

A sampler on its own connection reads both tenants' counters in ONE statement, again and
again, and checks reserved + settled + uncertain <= limit on every sample. It observes
COMMITTED snapshots; it does not and cannot observe every possible database state. The
stronger proof is the gate: A's committed exposure is exactly 10 x E with exactly 10 reserved
rows, and the 40 others were refused.

Pile-up gate: before any request is sent, the test holds a row lock on A's period row (an
open `UPDATE` by the runtime role on its own connection). All 50 requests then queue up inside
the gateways, the test waits until at least MIN_BLOCKED backends are queued behind the lock
(direct or indirect blockers, observed with pg_blocking_pids), and drops the lock. The queued
reserves are released together, so the race is not left to thread-start timing. With the real
code they queue at `SELECT ... FOR UPDATE` and then run one at a time; if that lock is removed
they all read the same counters, queue at the counter UPDATE and are all admitted. While the
lock is held no request can be answered, and every connection of both pools is busy: tenant B
is therefore sent when the lock is dropped, not before (a stalled tenant can starve another
tenant's requests of pool connections; see the carry-forwards).

Scope: the BOUNDED-USAGE scenario. Over-bound provider usage (Option B in ADR 0002, where a
tenant can exceed its limit by an unquantified amount) is excluded: the test provider always
reports usage inside the reservation bound.

Pool and timeouts the test relies on (all set explicitly in the gateway environment):
  - database pool: max 10 connections per process, 10 s wait for a connection, 3 s connect.
    A request holds a connection only for the key lookup and for the reserve transaction
    (milliseconds, serialized by the tenant's period-row lock). A held reservation holds NO
    connection (reserve -> commit -> provider -> settle in a new transaction). With 25 requests
    per process at most 10 sit in reserve at once and the other 15 wait for a connection,
    for about the time 25 serialized reserves take (tens of milliseconds, not seconds), far
    below the pool wait. During the pile-up all 20 connections are held by queued reserves
    and the other 30 requests wait for one; the pile-up is detected and released within 5 s,
    half of the 10 s pool wait. Two processes use at most 20 connections plus a few of the
    test's. Any 503, 5xx, timeout or other status fails the test.
  - ordering of bounds: pile-up wait (5 s) < pool wait (10 s) < other test deadlines (20 s)
    < provider gate (100 s) < HTTP client (110 s) < gateway provider timeout (120 s).
  - database waits (F2): the runtime defaults (lock 2 s, statement 10 s) would end this test's
    deliberately held lock with 503s, so the gateways run with lock 15 s / statement 30 s
    (DB_LOCK_TIMEOUT_MS / DB_STATEMENT_TIMEOUT_MS below). Why those values: the pile-up is
    released within 5 s of the lock being taken, so no queued reserve should wait anywhere near
    15 s (10 s of margin). (The pool wait and the lock wait happen at different stages of a
    request, so neither is claimed to end before the other.) 30 s is above this test's own 20 s
    internal deadline (TEST_DEADLINE); it is below the provider gate (100 s), the HTTP client
    (110 s) and the gateway provider timeout (120 s), which are separate bounds. The larger
    settings preserve the deliberately prolonged contention this test is built around. How this
    exact scenario behaves under the runtime defaults was NOT measured. The timeouts themselves
    are exercised by their own tests (test_db_timeouts.py), with short values.
  - LLMGW_AUTH_CONCURRENCY=16 (production default 2) so the per-process Argon2 semaphore does
    not throttle requests into reserve one or two at a time and hide a missing lock.

Every wait is bounded and fails with a message. Gateway processes are killed and reaped, the
sampler is stopped, and the executor is shut down without waiting, in `finally`. This test
FAILS (never skips) when PostgreSQL or a gateway process is unavailable.
"""

from __future__ import annotations

import shutil
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
import pytest
import yaml

from llm_gateway.ledger import estimate_micro_usd
from tests.conftest import REPO_ROOT
from tests.integration.gateway_harness import Gateways
from tests.integration.ledger_support import (
    IN_PRICE,
    OUT_PRICE,
    all_requests,
    counter_mismatches,
    counters,
    current_period,
    seed_period,
)

A_TENANT, A_APP = "stress-a", "stress-a-app"
B_TENANT, B_APP = "stress-b", "stress-b-app"
A_INPUT = "Summarise this."  # 15 bytes; the provider gate holds exactly this input
B_INPUT = "Describe a different text."  # not gated
MODEL = "mock-small"
OUTPUT_CAP = 256  # min(default 256, tenant 300, model 500)

A_TOTAL, A_FIT = 50, 10
B_WAVE_1, B_WAVE_2 = 5, 5  # wave 1 leaves with A; wave 2 after A's 40 refusals came back

E = estimate_micro_usd(len(A_INPUT.encode("utf-8")), OUTPUT_CAP, IN_PRICE, OUT_PRICE)
A_LIMIT = A_FIT * E + E // 2  # exactly 10 x E + E/2
B_LIMIT = 5_000_000

# Bounds, in the order they must nest (see the module docstring).
PILEUP_SECONDS = 5  # how long to wait for the requests to pile up behind the held lock
MIN_BLOCKED = 12  # backends that must be queued behind the held lock before it is released
POOL_TIMEOUT = 10  # gateway LLMGW_DB_POOL_TIMEOUT_SECONDS
DB_LOCK_TIMEOUT_MS = 15_000  # gateway LLMGW_DB_LOCK_TIMEOUT_MS (runtime default 2000)
DB_STATEMENT_TIMEOUT_MS = 30_000  # gateway LLMGW_DB_STATEMENT_TIMEOUT_MS (runtime default 10000)
TEST_DEADLINE = 20  # every other wait inside the test
GATE_MAX_SECONDS = 100  # the provider's own gate timeout
CLIENT_TIMEOUT = 110  # httpx, per request
PROVIDER_TIMEOUT = 120  # gateway LLMGW_PROVIDER_TIMEOUT_SECONDS
SAMPLER_HARD_SECONDS = 90  # the sampler ends by itself even if nobody stops it
SAMPLER_INTERVAL = 0.002

TENANT_YAML = """\
tenant_id: {tenant}
display_name: Stress test tenant
owner: stress-test
applications:
  - app_id: {app}
    description: Synthetic application for the 1.7 stress test
allowed_models: [mock-small]
monthly_budget_usd: "{budget}"
max_input_bytes: 4000
max_output_tokens: 300
data_classification: synthetic-only
requests_per_minute: 1000
cache: none
"""


def _usd(micro: int) -> str:
    return f"{micro // 1_000_000}.{micro % 1_000_000:06d}"


def write_test_config(root) -> None:
    """A TEST-ONLY config directory: the committed models.yaml, copied unchanged, and two
    tenants. The repo's own config/ is neither edited nor pointed at in a modified form."""
    (root / "tenants").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "config" / "models.yaml", root / "models.yaml")
    for tenant, app, limit in ((A_TENANT, A_APP, A_LIMIT), (B_TENANT, B_APP, B_LIMIT)):
        (root / "tenants" / f"{tenant}.yaml").write_text(
            TENANT_YAML.format(tenant=tenant, app=app, budget=_usd(limit))
        )


# --------------------------------------------------------------------------- sampler


class Sampler(threading.Thread):
    """Reads both tenants' counters in ONE statement, repeatedly, on its own connection.

    Each sample is one committed snapshot (a single statement in autocommit). It checks
    reserved + settled + uncertain <= limit and records the peak per tenant. Every failure
    (connection, query, a missing row, a violation) is kept and re-raised in the main thread by
    `check()`; the thread never dies silently.
    """

    SQL = (
        "SELECT tenant_id, reserved_micro_usd, settled_micro_usd, uncertain_micro_usd, "
        "budget_limit_micro_usd FROM llm_gateway.budget_periods "
        "WHERE tenant_id = ANY(%s) AND period_start = date_trunc('month', now() AT TIME ZONE 'UTC')::date"
    )

    def __init__(self, dsn: str, tenants: list[str]) -> None:
        super().__init__(name="budget-sampler", daemon=True)
        self._dsn, self._tenants = dsn, tenants
        self._stop_event = threading.Event()
        self.first = threading.Event()  # set after the first SUCCESSFUL, validated sample
        self.samples = 0
        self.peak: dict[str, int] = {}
        self.limit: dict[str, int] = {}
        self.violations: list[str] = []
        self.error: BaseException | None = None
        self.ended_early = False

    def run(self) -> None:
        deadline = time.monotonic() + SAMPLER_HARD_SECONDS
        try:
            with psycopg.connect(self._dsn, connect_timeout=5, autocommit=True) as conn:
                while not self._stop_event.is_set():
                    if time.monotonic() > deadline:
                        self.ended_early = True
                        return
                    rows = conn.execute(self.SQL, (self._tenants,)).fetchall()
                    self._record(rows)
                    self.first.set()
                    self._stop_event.wait(SAMPLER_INTERVAL)
        except BaseException as exc:  # noqa: BLE001 - handed to the main thread by check()
            self.error = exc

    def _record(self, rows) -> None:
        seen = {r[0] for r in rows}
        if seen != set(self._tenants):
            raise AssertionError(f"sample has period rows for {sorted(seen)}, expected {self._tenants}")
        for tenant, reserved, settled, uncertain, limit in rows:
            exposure = reserved + settled + uncertain
            self.peak[tenant] = max(self.peak.get(tenant, 0), exposure)
            self.limit[tenant] = limit
            if exposure > limit and len(self.violations) < 5:
                self.violations.append(
                    f"{tenant}: reserved {reserved} + settled {settled} + uncertain {uncertain} "
                    f"= {exposure} > limit {limit} (sample {self.samples + 1})"
                )
        self.samples += 1

    def wait_first(self, seconds: float = TEST_DEADLINE) -> None:
        deadline = time.monotonic() + seconds
        while not self.first.is_set():
            self.check()
            if not self.is_alive():
                pytest.fail("the sampler thread ended before its first sample")
            if time.monotonic() > deadline:
                pytest.fail(f"no successful sample after {seconds}s")
            time.sleep(0.01)
        self.check()

    def check(self) -> None:
        if self.error is not None:
            pytest.fail(f"sampler failed: {type(self.error).__name__}: {self.error}")
        if self.violations:
            pytest.fail("budget exceeded in a committed snapshot: " + "; ".join(self.violations))

    def finish(self) -> None:
        self._stop_event.set()
        if self.ident is not None:  # never started if an earlier setup step failed
            self.join(timeout=5)


# --------------------------------------------------------------------------- requests


def send(url_index: int, url: str, key, idem: str, text: str, tenant: str) -> dict:
    """One request on its own HTTP connection with its own Idempotency-Key header."""
    headers = {"Authorization": f"Bearer {key.key}", "Idempotency-Key": idem}
    with httpx.Client(timeout=CLIENT_TIMEOUT) as client:
        resp = client.post(
            f"{url}/v1/generate", json={"model": MODEL, "input": text}, headers=headers
        )
    try:
        body = resp.json()
    except ValueError:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    return {
        "tenant": tenant,
        "process": url_index,
        "idem": idem,
        "status": resp.status_code,
        "code": error.get("code") if isinstance(error, dict) else None,
        "request_id": body.get("request_id") if isinstance(body, dict) else None,
        "replayed": body.get("replayed") if isinstance(body, dict) else None,
    }


def _check_futures(futures) -> None:
    """Fail at once, with the exception type, if any finished request raised."""
    for f in futures:
        if f.done() and f.exception() is not None:
            exc = f.exception()
            pytest.fail(f"a request thread raised {type(exc).__name__}: {exc}")


def _wait_done(gws: Gateways, what: str, futures, count: int, sampler: Sampler) -> None:
    def ready() -> bool:
        _check_futures(futures)
        sampler.check()
        return sum(f.done() for f in futures) >= count

    gws.wait_until(what, ready, TEST_DEADLINE)


# Backends queued behind `holder`, directly or indirectly. In the lock queue a waiter can be
# blocked by the holder AND by earlier waiters, and pg_blocking_pids(waiter) may list only the
# waiters ahead of it, so the recursion follows the chain back to the holder.
BLOCKED_SQL = """
WITH RECURSIVE blocked(pid) AS (
    SELECT pid FROM pg_stat_activity WHERE %s::int = ANY(pg_blocking_pids(pid))
  UNION
    SELECT a.pid FROM pg_stat_activity a JOIN blocked b ON b.pid = ANY(pg_blocking_pids(a.pid))
)
SELECT count(*) FROM blocked
"""


def wait_for_pileup(watcher, holder_pid: int, futures, sampler: Sampler) -> int:
    """Wait (bounded) until at least MIN_BLOCKED backends are queued behind the held lock.
    Returns the largest blocked count seen. While the lock is held nothing can be answered, so
    a finished request is a failure."""
    deadline = time.monotonic() + PILEUP_SECONDS
    most = 0
    while True:
        (blocked,) = watcher.execute(BLOCKED_SQL, (holder_pid,)).fetchone()
        most = max(most, blocked)
        if most >= MIN_BLOCKED:
            return most
        _check_futures(futures)
        sampler.check()
        if time.monotonic() > deadline:
            pytest.fail(
                f"only {most} backends were blocked behind the held lock after {PILEUP_SECONDS}s "
                f"(needed at least {MIN_BLOCKED})"
            )
        time.sleep(0.01)


def _by_tenant_state(rows) -> Counter:
    return Counter((r["tenant_id"], r["state"]) for r in rows)


# --------------------------------------------------------------------------- the test


def test_fifty_parallel_requests_never_exceed_the_budget_and_do_not_disturb_another_tenant(
    pg, tmp_path, insert_key
):
    assert 10 * E < A_LIMIT < 11 * E and A_LIMIT - 10 * E == E // 2  # the budget fits exactly 10
    cfg = tmp_path / "config"
    write_test_config(cfg)
    spec = yaml.safe_load((cfg / "models.yaml").read_text())["models"][MODEL]
    assert (spec["input_micro_usd_per_1k_tokens"], spec["output_micro_usd_per_1k_tokens"]) == (
        IN_PRICE,
        OUT_PRICE,
    ), "pricing changed: models.yaml no longer matches IN_PRICE/OUT_PRICE, so E and A's limit are wrong"
    key_a =insert_key(A_APP, A_TENANT)  # separate synthetic credentials per tenant
    key_b = insert_key(B_APP, B_TENANT)
    period = current_period(pg)
    seed_period(pg, A_TENANT, period, limit=A_LIMIT)  # stored limit == configured limit
    seed_period(pg, B_TENANT, period, limit=B_LIMIT)

    gws = Gateways(
        pg,
        tmp_path,
        config_dir=cfg,
        extra_env={
            "LLMGW_PROVIDER_TIMEOUT_SECONDS": str(PROVIDER_TIMEOUT),
            "LLMGW_DB_POOL_MAX_SIZE": "10",
            "LLMGW_DB_POOL_TIMEOUT_SECONDS": str(POOL_TIMEOUT),
            "LLMGW_DB_CONNECT_TIMEOUT_SECONDS": "3",
            "LLMGW_DB_LOCK_TIMEOUT_MS": str(DB_LOCK_TIMEOUT_MS),
            "LLMGW_DB_STATEMENT_TIMEOUT_MS": str(DB_STATEMENT_TIMEOUT_MS),
            "LLMGW_AUTH_CONCURRENCY": "16",
            "GATE_ONLY_INPUT": A_INPUT,
            "GATE_MAX_SECONDS": str(GATE_MAX_SECONDS),
        },
    )
    sampler = Sampler(pg.runtime, [A_TENANT, B_TENANT])
    pool = ThreadPoolExecutor(max_workers=A_TOTAL + B_WAVE_1 + B_WAVE_2, thread_name_prefix="req")
    holder = watcher = None  # opened inside the try, closed in the finally
    try:
        gws.start()
        gws.wait_ready()
        assert len(gws.urls) == 2

        # The sampler must be working BEFORE any request is released.
        sampler.start()
        sampler.wait_first()

        def submit(n: int, tenant: str, key, text: str) -> object:
            idx = n % 2  # alternate between the two gateway processes
            return pool.submit(send, idx, gws.urls[idx], key, f"{tenant}-{n:03d}", text, tenant)

        # ---- pile-up gate -----------------------------------------------------------------
        # Hold A's period row (runtime role, its own connection; it may update the counters).
        # With the real code every reserve queues at `SELECT ... FOR UPDATE`; without that lock
        # every reserve would read the same counters and queue at the counter UPDATE instead.
        # Either way the requests pile up, and are released together when the lock is dropped.
        holder = psycopg.connect(pg.runtime, connect_timeout=5)  # a transaction stays open
        watcher = psycopg.connect(pg.runtime, connect_timeout=5, autocommit=True)
        holder.execute(
            "UPDATE llm_gateway.budget_periods SET reserved_micro_usd = reserved_micro_usd "
            "WHERE tenant_id = %s AND period_start = %s",
            (A_TENANT, period),
        )
        (holder_pid,) = holder.execute("SELECT pg_backend_pid()").fetchone()

        a_futures = [submit(n, A_TENANT, key_a, A_INPUT) for n in range(A_TOTAL)]
        blocked = wait_for_pileup(watcher, holder_pid, a_futures, sampler)
        assert not any(f.done() for f in a_futures), "a request was answered while A's row was locked"
        holder.rollback()  # release: the queued reserves now run
        # B's first wave leaves with A's drain; the other five follow after A's refusals.
        b1_futures = [submit(n, B_TENANT, key_b, B_INPUT) for n in range(B_WAVE_1)]

        all_futures = a_futures + b1_futures
        # ---- gate: A's 40 refusals and B's first wave are answered; A's 10 are held ----------
        _wait_done(gws, "A's 40 refusals and B's first wave", all_futures, 40 + B_WAVE_1, sampler)
        # B's second wave leaves while A's 10 reservations are still held.
        b2_futures = [
            submit(B_WAVE_1 + n, B_TENANT, key_b, B_INPUT) for n in range(B_WAVE_2)
        ]
        b_futures = b1_futures + b2_futures
        all_futures = a_futures + b_futures
        _wait_done(gws, "B's second wave", b_futures, B_WAVE_1 + B_WAVE_2, sampler)
        gws.wait_until(
            "A's 10 held calls and B's 10 calls in the provider",
            lambda: gws.calls() >= A_FIT + B_WAVE_1 + B_WAVE_2,
            TEST_DEADLINE,
        )
        gws.wait_until(
            "the sampler to observe A at its gated exposure",
            lambda: sampler.check() or sampler.peak.get(A_TENANT, 0) >= A_FIT * E,
            TEST_DEADLINE,
        )

        a_done = [f for f in a_futures if f.done()]
        a_held = [f for f in a_futures if not f.done()]
        a_refused = [f.result() for f in a_done]
        assert len(a_refused) == A_TOTAL - A_FIT and len(a_held) == A_FIT, (
            f"expected 40 refusals and 10 held, got {len(a_refused)} and {len(a_held)}"
        )
        assert {(r["status"], r["code"]) for r in a_refused} == {(402, "budget_exceeded")}
        b_results = [f.result() for f in b_futures]
        assert [r["status"] for r in b_results] == [200] * (B_WAVE_1 + B_WAVE_2), (
            f"B must be admitted and answered while A is held: {Counter(r['status'] for r in b_results)}"
        )
        assert Counter(r["process"] for r in b_results) == {0: 5, 1: 5}  # B used both processes
        assert gws.calls() == A_FIT + B_WAVE_1 + B_WAVE_2  # the 40 refusals made no provider call

        rows = all_requests(pg)
        by = _by_tenant_state(rows)
        assert by == {(A_TENANT, "reserved"): A_FIT, (B_TENANT, "settled"): 10}, dict(by)
        a_gate, b_gate = counters(pg, A_TENANT), counters(pg, B_TENANT)
        assert (a_gate["reserved"], a_gate["settled"], a_gate["uncertain"]) == (A_FIT * E, 0, 0)
        b_rows = [r for r in rows if r["tenant_id"] == B_TENANT]
        assert (b_gate["reserved"], b_gate["uncertain"]) == (0, 0)  # B: no outstanding reservation
        assert b_gate["settled"] == sum(r["settled_micro_usd"] for r in b_rows) > 0
        assert a_gate["limit"] == A_LIMIT and b_gate["limit"] == B_LIMIT
        assert counter_mismatches(pg) == []
        sampler.check()
        assert sampler.peak[A_TENANT] == A_FIT * E, (  # exactly 10 x E, never more
            f"A's committed exposure peaked at {sampler.peak[A_TENANT]}, expected {A_FIT * E}"
        )
        assert sampler.peak[B_TENANT] <= B_LIMIT

        # ---- release: A's 10 held requests finish -----------------------------------------
        gws.release.write_text("go")
        _wait_done(gws, "A's 10 held requests", a_futures, A_TOTAL, sampler)
        a_results = [f.result() for f in a_futures]
        assert all(f.done() for f in all_futures)
        assert Counter(r["process"] for r in a_results) == {0: 25, 1: 25}  # A used both, evenly

        # ---- after completion -------------------------------------------------------------
        results = a_results + b_results
        assert len({r["idem"] for r in results}) == len(results) == 60  # distinct Idempotency-Keys
        assert {r["status"] for r in results} <= {200, 402}, Counter(r["status"] for r in results)
        statuses = {
            t: Counter(r["status"] for r in results if r["tenant"] == t)
            for t in (A_TENANT, B_TENANT)
        }
        assert statuses[A_TENANT] == {200: A_FIT, 402: A_TOTAL - A_FIT}
        assert statuses[B_TENANT] == {200: B_WAVE_1 + B_WAVE_2}
        accepted = [r for r in results if r["status"] == 200]
        assert all(r["replayed"] is False for r in accepted)

        sampler.finish()
        sampler.check()
        assert not sampler.ended_early and sampler.samples >= 20, (
            f"sampler took {sampler.samples} samples (ended early: {sampler.ended_early})"
        )

        rows = all_requests(pg)
        by = _by_tenant_state(rows)
        assert by == {(A_TENANT, "settled"): A_FIT, (B_TENANT, "settled"): 10}, dict(by)
        assert gws.calls() == len(accepted) == len(rows) == 20  # calls = accepted = rows
        assert {r["idempotency_key"] for r in rows} == {r["idem"] for r in accepted}  # 402s: no rows
        assert {str(r["id"]) for r in rows} == {r["request_id"] for r in accepted}
        assert {str(r["id"]) for r in rows if r["tenant_id"] == A_TENANT} == {
            r["request_id"] for r in accepted if r["tenant"] == A_TENANT
        }
        mismatches = counter_mismatches(pg)
        assert mismatches == []
        final = {t: counters(pg, t) for t in (A_TENANT, B_TENANT)}
        for tenant in (A_TENANT, B_TENANT):
            tenant_rows = [r for r in rows if r["tenant_id"] == tenant]
            assert final[tenant]["reserved"] == 0 and final[tenant]["uncertain"] == 0
            assert final[tenant]["settled"] == sum(r["settled_micro_usd"] for r in tenant_rows)
        pids = {line.split("pid=")[1] for line in gws.call_log.read_text().splitlines()}
        assert len(pids) == 2  # provider calls came from both gateway processes

        print(
            "\n[evidence budget-stress]"
            f"\n  E={E} A_limit={A_LIMIT} (10 x E + E/2) B_limit={B_LIMIT}"
            f"\n  HTTP status counts: A={dict(statuses[A_TENANT])} B={dict(statuses[B_TENANT])}"
            f"\n  sampler: {sampler.samples} committed-snapshot samples, no violation"
            f"\n  A peak committed exposure {sampler.peak[A_TENANT]} / limit {sampler.limit[A_TENANT]}"
            f"\n  B peak committed exposure {sampler.peak[B_TENANT]} / limit {sampler.limit[B_TENANT]}"
            f"\n  rows by tenant/state: {dict(by)}"
            f"\n  provider calls: {gws.calls()} from {len(pids)} processes"
            f"\n  counter mismatches: {len(mismatches)}"
            f"\n  pile-up gate: {blocked} backends blocked behind the held lock (needed {MIN_BLOCKED})"
        )
    finally:
        for conn in (holder, watcher):  # an open holder transaction would otherwise keep the lock
            if conn is not None:
                try:
                    conn.close()  # rolls back anything still open
                except Exception:  # noqa: BLE001 - cleanup must never mask the test's failure
                    pass
        sampler.finish()
        gws.close()  # kills and reaps both processes; blocked request threads then fail fast
        pool.shutdown(wait=False, cancel_futures=True)  # never waits for a stuck thread
        gws.release.unlink(missing_ok=True)


def test_a_gateway_that_cannot_start_fails_the_test_quickly_instead_of_skipping_or_hanging(
    pg, tmp_path
):
    """Mandatory-infrastructure rule: an unusable gateway process is a FAILURE with a message.
    LLMGW_DB_POOL_MAX_SIZE=0 is invalid, so the process exits during start-up."""
    gws = Gateways(pg, tmp_path, extra_env={"LLMGW_DB_POOL_MAX_SIZE": "0"})
    started = time.monotonic()
    try:
        gws.start()
        with pytest.raises(pytest.fail.Exception, match="gateway exited early"):
            gws.wait_ready()
    finally:
        gws.close()
    assert time.monotonic() - started < 15  # it ended at once; it did not wait out the 30 s bound
    assert all(proc.poll() is not None for proc, *_ in gws.procs)  # reaped
