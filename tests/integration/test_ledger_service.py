"""Ledger behaviour that needs direct control of the service or the ledger: cancellation,
original-period settlement, and bigint overflow of the aggregate counters. Real PostgreSQL,
runtime role, one event loop per test.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import psycopg
import pytest

from llm_gateway.auth import Principal
from llm_gateway.config import load_config
from llm_gateway.generate import GenerateCommand, GenerateService
from llm_gateway.ledger import (
    BudgetExceeded,
    Ledger,
    ReportedUsage,
    Reservation,
    ReserveCommand,
    estimate_micro_usd,
)
from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT
from tests.integration.ledger_support import (
    BIGINT_MAX,
    IN_PRICE,
    OUT_PRICE,
    FaultPool,
    all_requests,
    counters,
    current_period,
    previous_period,
    request_row,
    run_with_ledger,
    seed_period,
    seed_reserved_request,
    wait_event,
)

INPUT = "Summarise this."  # 15 bytes -> estimate 392 at the default cap of 256


def command(key) -> GenerateCommand:
    return GenerateCommand(
        Principal(key.key_id, RETAIL_APP, RETAIL_TENANT), "mock-small", INPUT, 256
    )


def service(config, ledger, provider, pending) -> GenerateService:
    return GenerateService(
        config,
        {"mock": provider},
        timeout_seconds=60,
        ledger=ledger,
        worker_id="test-worker",
        pending=pending,
        grace_seconds=60,
    )


class Hang:
    """A provider that never answers; `started` fires when it is called."""

    def __init__(self) -> None:
        self.calls = 0
        self.started: asyncio.Event | None = None

    async def generate(self, request):
        self.calls += 1
        self.started.set()
        await asyncio.sleep(60)


async def drain(pending: set) -> None:
    if pending:
        await asyncio.wait(set(pending), timeout=10)


# --------------------------------------------------------------------------- cancellation


def test_cancellation_during_the_provider_call_ends_as_unknown_and_still_propagates(
    pg, insert_key, repo_config_dir
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    config = load_config(repo_config_dir)

    async def scenario(ledger, _pool):
        pending, provider = set(), Hang()
        provider.started = asyncio.Event()
        task = asyncio.create_task(service(config, ledger, provider, pending).run(command(key)))
        await wait_event(provider.started, "the provider call to start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # never swallowed, never a response
            await task
        assert task.cancelled()
        await drain(pending)
        return provider

    provider = run_with_ledger(pg, scenario)
    assert provider.calls == 1
    (row,) = all_requests(pg)
    assert row["state"] == "unknown" and row["error_code"] == "cancelled"
    assert row["uncertain_micro_usd"] == row["estimated_micro_usd"] == 392  # kept, not refunded
    assert counters(pg, RETAIL_TENANT) == {"reserved": 0, "settled": 0, "uncertain": 392, "limit": 5_000_000}


def test_cancellation_while_settling_still_completes_the_settlement(
    pg, insert_key, repo_config_dir
):
    """The provider answered, so the outcome is known: it must be settled, not left reserved
    and not recorded as unknown. The write is shielded and finishes after the cancel."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    config = load_config(repo_config_dir)
    in_settle: dict = {}

    class SlowSettle(Ledger):
        async def _attempt(self, res, intent):
            in_settle["event"].set()
            await asyncio.sleep(0.3)  # the cancel arrives during this
            return await super()._attempt(res, intent)

    class Answers:
        calls = 0

        async def generate(self, request):
            from llm_gateway.providers import Outcome, ProviderResult

            Answers.calls += 1
            return ProviderResult(Outcome.SUCCESS, "tok1", 4, 10)

    async def scenario(_ledger, pool):
        pending = set()
        in_settle["event"] = asyncio.Event()
        task = asyncio.create_task(
            service(config, SlowSettle(pool), Answers(), pending).run(command(key))
        )
        await wait_event(in_settle["event"], "the settle write to start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pending, "the settle must still be running in its own task"
        await drain(pending)

    run_with_ledger(pg, scenario)
    assert Answers.calls == 1
    (row,) = all_requests(pg)
    assert row["state"] == "settled" and row["settled_micro_usd"] == 2 + 15
    assert counters(pg, RETAIL_TENANT)["settled"] == 17 and counters(pg, RETAIL_TENANT)["reserved"] == 0


def test_a_cancelled_requests_unknown_write_that_cannot_complete_leaves_it_reserved(
    pg, insert_key, repo_config_dir
):
    """If the database is gone when the cancellation write runs, the row stays `reserved`:
    counted, never refunded, never lost. The cancellation still propagates."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    config = load_config(repo_config_dir)

    async def scenario(_ledger, pool):
        pending, provider = set(), Hang()
        provider.started = asyncio.Event()
        # Connection 1 is the reserve; every later connection (the cancel write) fails.
        ledger = Ledger(FaultPool(pool, fail_connections_from=2))
        task = asyncio.create_task(service(config, ledger, provider, pending).run(command(key)))
        await wait_event(provider.started, "the provider call to start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await drain(pending)

    run_with_ledger(pg, scenario)
    (row,) = all_requests(pg)
    assert row["state"] == "reserved"
    assert counters(pg, RETAIL_TENANT)["reserved"] == 392


def test_cancellation_during_reserve_never_calls_the_provider_and_keeps_any_row(
    pg, insert_key, repo_config_dir
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    config = load_config(repo_config_dir)
    committed = {}

    class CancelledAfterCommit(Ledger):
        async def reserve(self, cmd):
            res = await super().reserve(cmd)  # the reservation IS committed...
            committed["event"].set()
            await asyncio.sleep(60)  # ...but the caller is cancelled before it learns that
            return res

    async def scenario(_ledger, pool):
        pending, provider = set(), Hang()
        provider.started = asyncio.Event()
        committed["event"] = asyncio.Event()
        task = asyncio.create_task(
            service(config, CancelledAfterCommit(pool), provider, pending).run(command(key))
        )
        await wait_event(committed["event"], "the reservation commit")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return provider

    provider = run_with_ledger(pg, scenario)
    assert provider.calls == 0
    (row,) = all_requests(pg)
    assert row["state"] == "reserved"  # counted until an operator resolves it (ADR 0002)
    assert counters(pg, RETAIL_TENANT)["reserved"] == 392


# --------------------------------------------------------------------------- periods


def reservation(rid, period, estimated=392, pricing_version="mock-2026-11") -> Reservation:
    return Reservation(
        rid, RETAIL_TENANT, period, estimated, datetime.now(timezone.utc), pricing_version
    )


def test_a_settlement_reports_the_pricing_version_stored_on_the_row(pg, insert_key):
    """The row was priced with 'mock-2025-01'. The in-memory reservation carries a different
    label and the configuration says 'mock-2026-11': neither may leak into the settlement,
    on the first settle or on the read-back of a repeated one."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    rid = seed_reserved_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, period, 392, pricing_version="mock-2025-01"
    )
    res = reservation(rid, period, pricing_version="caller-side-label")

    async def scenario(ledger, _pool):
        return await ledger.settle(res, 4, 10), await ledger.settle(res, 4, 10)

    first, repeated = run_with_ledger(pg, scenario)
    assert first.confirmed and first.state == "settled"
    assert first.pricing_version == "mock-2025-01"
    assert repeated.confirmed and repeated.pricing_version == "mock-2025-01"  # read back
    assert request_row(pg, rid)["pricing_version"] == "mock-2025-01"  # and never rewritten


def test_reserve_returns_the_version_it_stored(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    res = reserve_one(pg, key)
    assert res.pricing_version == request_row(pg, res.request_id)["pricing_version"]


@pytest.mark.parametrize("how", ["settle", "release", "unknown"])
def test_every_transition_uses_the_stored_period_across_a_month_boundary(pg, insert_key, how):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    prev, cur = previous_period(pg), current_period(pg)
    seed_period(pg, RETAIL_TENANT, cur)  # this month already has its own row
    rid = seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, prev, 392)  # last month's

    async def scenario(ledger, _pool):
        res = reservation(rid, prev)
        if how == "settle":
            return await ledger.settle(res, 4, 10)
        if how == "release":
            return await ledger.release(res, "mock_failed")
        return await ledger.mark_unknown(res, "mock_unknown")

    st = run_with_ledger(pg, scenario)
    assert st.confirmed and st.budget_period == prev
    spent = {"settle": (17, 0), "release": (0, 0), "unknown": (0, 392)}[how]
    assert counters(pg, RETAIL_TENANT, prev) == {
        "reserved": 0, "settled": spent[0], "uncertain": spent[1], "limit": 5_000_000
    }
    # This month's period is untouched.
    assert counters(pg, RETAIL_TENANT, cur) == {"reserved": 0, "settled": 0, "uncertain": 0, "limit": 5_000_000}
    assert request_row(pg, rid)["budget_period"] == prev


def test_reserve_takes_its_period_from_the_database_clock(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    prev, cur = previous_period(pg), current_period(pg)
    seed_period(pg, RETAIL_TENANT, prev, reserved=0)  # an old period exists and stays alone

    async def scenario(ledger, _pool):
        return await ledger.reserve(
            ReserveCommand(
                request_id=str(uuid.uuid4()), tenant_id=RETAIL_TENANT, app_id=RETAIL_APP,
                key_id=key.key_id, model="mock-small", provider="mock",
                pricing_version="mock-2026-11", input_price_micro_usd_per_1k=IN_PRICE,
                output_price_micro_usd_per_1k=OUT_PRICE, max_output_tokens=256, input_bytes=15,
                estimated_micro_usd=392, budget_limit_micro_usd=5_000_000, worker_id="t",
            )
        )

    res = run_with_ledger(pg, scenario)
    assert res.budget_period == cur != prev  # the UTC month of PostgreSQL's now()
    assert counters(pg, RETAIL_TENANT, cur)["reserved"] == 392
    assert counters(pg, RETAIL_TENANT, prev)["reserved"] == 0


# --------------------------------------------------------------------------- overflow


def reserve_one(pg, key, ledger_fn=None):
    async def scenario(ledger, _pool):
        res = await ledger.reserve(
            ReserveCommand(
                request_id=str(uuid.uuid4()), tenant_id=RETAIL_TENANT, app_id=RETAIL_APP,
                key_id=key.key_id, model="mock-small", provider="mock",
                pricing_version="mock-2026-11", input_price_micro_usd_per_1k=IN_PRICE,
                output_price_micro_usd_per_1k=OUT_PRICE, max_output_tokens=1, input_bytes=15,
                estimated_micro_usd=estimate_micro_usd(15, 1, IN_PRICE, OUT_PRICE),  # 10
                budget_limit_micro_usd=5_000_000, worker_id="t",
            )
        )
        return await ledger_fn(ledger, res) if ledger_fn else res

    return run_with_ledger(pg, scenario)


def set_counter(pg, column: str, value: int) -> None:
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:  # seeds what the app cannot
        conn.execute(f"UPDATE llm_gateway.budget_periods SET {column} = %s", (value,))


def test_a_reported_cost_that_does_not_fit_beside_the_counter_books_the_estimate(pg, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    res = reserve_one(pg, key)
    set_counter(pg, "uncertain_micro_usd", BIGINT_MAX - 100_000)  # room for E (10) but not R

    async def go(ledger, res):
        return await ledger.mark_unknown(
            res, "adapter_invalid_result", ReportedUsage(3, 10**9, "output_cap")  # R = 1.5e9
        )

    st = run_with_ledger(pg, lambda ledger, p: go(ledger, res))
    assert st.confirmed and st.state == "unknown" and st.uncertain_micro_usd == 10  # E, not R
    row = request_row(pg, res.request_id)
    assert row["uncertain_micro_usd"] == 10 and row["cost_anomaly"] is True
    assert row["reported_cost_micro_usd"] == 2 + 1_500_000_000 // 1  # recorded, not booked
    assert counters(pg, RETAIL_TENANT)["uncertain"] == BIGINT_MAX - 100_000 + 10  # no overflow

    # The unbooked excess fails the tenant closed for the period (and available is negative).
    async def again(ledger, _pool):
        with pytest.raises(BudgetExceeded):
            await ledger.reserve(
                ReserveCommand(
                    request_id=str(uuid.uuid4()), tenant_id=RETAIL_TENANT, app_id=RETAIL_APP,
                    key_id=key.key_id, model="mock-small", provider="mock",
                    pricing_version="mock-2026-11", input_price_micro_usd_per_1k=IN_PRICE,
                    output_price_micro_usd_per_1k=OUT_PRICE, max_output_tokens=1, input_bytes=1,
                    estimated_micro_usd=1, budget_limit_micro_usd=5_000_000, worker_id="t",
                )
            )

    run_with_ledger(pg, again)
    assert len(all_requests(pg)) == 1


@pytest.mark.parametrize(
    ("how", "column"), [("unknown", "uncertain_micro_usd"), ("settle", "settled_micro_usd")]
)
def test_an_amount_that_cannot_be_booked_at_all_leaves_the_reservation_untouched(
    pg, insert_key, how, column
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    res = reserve_one(pg, key)
    set_counter(pg, column, BIGINT_MAX - 1)  # even the 10 micro-USD estimate cannot be added
    before = counters(pg, RETAIL_TENANT)

    async def go(ledger, _pool):
        if how == "settle":
            return await ledger.settle(res, 1, 1)
        return await ledger.mark_unknown(res, "mock_unknown")

    st = run_with_ledger(pg, go)
    assert (st.state, st.confirmed) == ("reserved", False)  # reported as unconfirmed
    assert st.settled_micro_usd is None and st.uncertain_micro_usd is None
    assert request_row(pg, res.request_id)["state"] == "reserved"  # not refunded, not lost
    assert counters(pg, RETAIL_TENANT) == before  # not one counter moved


def test_release_never_needs_room_in_the_other_counters(pg, insert_key):
    """A definitively non-billable failure is released even next to enormous counters: it only
    subtracts from `reserved`."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    res = reserve_one(pg, key)
    set_counter(pg, "uncertain_micro_usd", BIGINT_MAX)
    st = run_with_ledger(pg, lambda ledger, p: ledger.release(res, "mock_failed"))
    assert (st.state, st.confirmed) == ("released", True)
    assert counters(pg, RETAIL_TENANT)["reserved"] == 0


# --------------------------------------------------------------------------- lock order


@pytest.mark.parametrize("how", ["settle", "unknown", "release"])
def test_a_transition_locks_the_period_row_before_its_request_row(pg, insert_key, how):
    """ADR 0002: period row -> request row, in every path. Prove it: hold the period row's lock
    in another session and start the transition. It must WAIT on the period, and while it
    waits it must not yet hold the request row (NOWAIT on that row succeeds). Locking in the
    other order would hold the request row here and fail this test."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    rid = seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, period, 392)
    final_state = {"settle": "settled", "unknown": "unknown", "release": "released"}[how]

    async def connect() -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(pg.migration, connect_timeout=5)

    async def scenario(ledger, _pool):
        res = reservation(rid, period)
        async with await connect() as holder, await connect() as probe:
            await holder.execute(
                "SELECT 1 FROM llm_gateway.budget_periods WHERE tenant_id = %s "
                "AND period_start = %s FOR UPDATE",
                (RETAIL_TENANT, period),
            )
            work = {
                "settle": lambda: ledger.settle(res, 4, 10),
                "unknown": lambda: ledger.mark_unknown(res, "mock_unknown"),
                "release": lambda: ledger.release(res, "mock_failed"),
            }[how]
            task = asyncio.create_task(work())
            await asyncio.sleep(0.5)
            assert not task.done(), "the transition should be waiting for the period lock"
            await probe.execute(  # raises LockNotAvailable if the waiter already holds the row
                "SELECT 1 FROM llm_gateway.requests WHERE id = %s FOR UPDATE NOWAIT", (rid,)
            )
            await probe.rollback()
            await holder.rollback()  # release the period lock
            return await asyncio.wait_for(task, 10)

    st = run_with_ledger(pg, scenario)
    assert st.confirmed
    assert st.state == final_state


# --------------------------------------------------------------------------- FAILED results


class Fails:
    """A provider that answers FAILED with the given reason; counts its calls."""

    def __init__(self, reason) -> None:
        self.reason, self.calls = reason, 0

    async def generate(self, request):
        from llm_gateway.providers import Outcome, ProviderResult

        self.calls += 1
        return ProviderResult(Outcome.FAILED, reason=self.reason)


def run_failed(pg, key, repo_config_dir, reason):
    config = load_config(repo_config_dir)
    provider = Fails(reason)

    async def scenario(ledger, _pool):
        return await service(config, ledger, provider, set()).run(command(key))

    return run_with_ledger(pg, scenario), provider


@pytest.mark.parametrize("reason", ["timeout", None, "some-new-error", ["mock_failed"]])
def test_an_ambiguous_failed_result_keeps_its_budget_allocation(
    pg, insert_key, repo_config_dir, reason
):
    """FAILED without a recognized non-billable reason must not refund: the row ends `unknown`,
    the 392 stays counted (as uncertain), and the provider was called once."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    result, provider = run_failed(pg, key, repo_config_dir, reason)
    assert provider.calls == 1
    assert result.outcome.value == "unknown" and result.output is None
    (row,) = all_requests(pg)
    assert row["state"] == "unknown" and row["error_code"] == "adapter_invalid_result"
    assert row["uncertain_micro_usd"] == row["estimated_micro_usd"] == 392
    assert counters(pg, RETAIL_TENANT) == {
        "reserved": 0, "settled": 0, "uncertain": 392, "limit": 5_000_000
    }  # fmt: skip


def test_a_failed_result_with_the_recognized_reason_is_released_in_full(
    pg, insert_key, repo_config_dir
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    result, provider = run_failed(pg, key, repo_config_dir, "mock_failed")
    assert provider.calls == 1 and result.outcome.value == "failed"
    (row,) = all_requests(pg)
    assert (row["state"], row["error_code"]) == ("released", "mock_failed")
    assert counters(pg, RETAIL_TENANT) == {
        "reserved": 0, "settled": 0, "uncertain": 0, "limit": 5_000_000
    }  # fmt: skip


# --------------------------------------------------------------------------- reservation identity


def seed_mismatch(pg, key, how):
    """A real `reserved` request (demo-retail, current period) and a reservation that names the
    right request id but a DIFFERENT tenant or period. That other period row exists and holds a
    matching 392 reserved, so the period lock and the counter checks pass and only the
    request-row identity check can refuse it. Returns (request_id, reservation, other_tenant,
    other_period)."""
    period = current_period(pg)
    rid = seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, period, 392)
    if how == "period":
        other_tenant, other_period = RETAIL_TENANT, previous_period(pg)
    else:
        other_tenant, other_period = "demo-docs", period
    seed_period(pg, other_tenant, other_period, reserved=392)
    wrong = Reservation(
        rid, other_tenant, other_period, 392, datetime.now(timezone.utc), "mock-2026-11"
    )
    return rid, wrong, other_tenant, other_period


def ledger_snapshot(pg, rid, other_tenant, other_period) -> dict:
    return {
        "request": request_row(pg, rid),
        "own_period": counters(pg, RETAIL_TENANT),
        "other_period": counters(pg, other_tenant, other_period),
    }


def transition(ledger, res, op):
    return {
        "settle": lambda: ledger.settle(res, 4, 10),
        "release": lambda: ledger.release(res, "mock_failed"),
        "unknown": lambda: ledger.mark_unknown(res, "mock_unknown"),
    }[op]()


@pytest.mark.parametrize("op", ["settle", "release", "unknown"])
@pytest.mark.parametrize("how", ["period", "tenant"])
def test_a_reservation_that_does_not_match_the_stored_row_changes_nothing(pg, insert_key, how, op):
    """The request id is right but the reservation's budget_period (or tenant_id) is not the
    stored row's. The ledger must refuse: the row stays `reserved`, and no counter moves, on
    the row's own period or on the period the reservation names."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    rid, wrong, other_tenant, other_period = seed_mismatch(pg, key, how)
    before = ledger_snapshot(pg, rid, other_tenant, other_period)
    assert before["request"]["state"] == "reserved"

    st = run_with_ledger(pg, lambda ledger, _pool: transition(ledger, wrong, op))

    assert (st.state, st.confirmed) == ("reserved", False)  # unconfirmed, nothing refunded
    assert st.settled_micro_usd is None and st.uncertain_micro_usd is None
    assert ledger_snapshot(pg, rid, other_tenant, other_period) == before
    assert before["own_period"]["reserved"] == 392 and before["other_period"]["reserved"] == 392


@pytest.mark.parametrize("how", ["period", "tenant"])
def test_a_mismatched_reservation_cannot_read_back_another_requests_result(pg, insert_key, how):
    """Once the real row is settled, a reservation with the wrong tenant or period must not
    be told 'settled' (and so must not learn the amounts) through the read-back."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    rid, wrong, other_tenant, other_period = seed_mismatch(pg, key, how)
    right = reservation(rid, current_period(pg))

    async def scenario(ledger, _pool):
        first = await ledger.settle(right, 4, 10)
        again = await ledger.settle(wrong, 4, 10)
        return first, again

    first, again = run_with_ledger(pg, scenario)
    assert (first.state, first.confirmed, first.settled_micro_usd) == ("settled", True, 17)
    assert (again.state, again.confirmed) == ("reserved", False)
    assert again.settled_micro_usd is None
    assert counters(pg, other_tenant, other_period)["reserved"] == 392  # still untouched
    assert counters(pg, other_tenant, other_period)["settled"] == 0
