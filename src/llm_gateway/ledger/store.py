"""The spend ledger on PostgreSQL (ADR 0002). Runtime role only.

Rules this module enforces:
- Reserve is one short transaction that is COMMITTED before the caller touches a provider.
  Settle is a NEW transaction. No transaction or pooled connection exists during the provider
  call: every method acquires a connection and releases it before returning.
- Lock order, everywhere: the (tenant, period) budget row first, then the request row.
- Every state transition is a guarded UPDATE (`WHERE id = $1 AND state = 'reserved'`) in the
  same transaction as its counter change, so a retried or concurrent settle moves the
  counters at most once.
- Releases happen only for `release()`, which the caller uses only for a provider outcome that
  is definitively non-billable. An ambiguous commit, an unreadable row, an unaccountable
  amount or a failed settle NEVER refunds: the reservation stays counted.
- A retry only repeats the settle transaction, after reading the row back. The provider is
  never called here.
- Money is integer micro-USD; every value is range-checked against bigint before it is written.

Nothing here logs prompts, outputs, credentials or amounts reported by a provider.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Literal

import structlog
from psycopg_pool import AsyncConnectionPool

from llm_gateway.ledger.pricing import (
    BIGINT_MAX,
    cost_micro_usd,
    fits_bigint,
    reported_cost_or_none,
)

log = structlog.get_logger("llm_gateway.ledger")

_SCHEMA = "llm_gateway"
# The period is the UTC month of PostgreSQL's clock, so skewed gateway clocks still agree.
_PERIOD_NOW = "date_trunc('month', now() AT TIME ZONE 'UTC')::date"

SETTLE_ATTEMPTS = 3
_BACKOFF_SECONDS = (0.0, 0.05, 0.2)

Breach = Literal["output_cap", "input_bound", "both", "estimate_exceeded"]


class LedgerUnavailable(Exception):
    """The ledger cannot be used. `commit_ambiguous` is True only if the failure happened
    while committing a reservation, so a `reserved` row may exist (no provider was called)."""

    def __init__(self, *, commit_ambiguous: bool = False) -> None:
        self.commit_ambiguous = commit_ambiguous
        super().__init__("ledger unavailable")


class BudgetExceeded(Exception):
    """The estimate does not fit, or the period has unaccounted over-bound usage."""

    def __init__(self, reason: Literal["insufficient", "unaccounted_usage"]) -> None:
        self.reason = reason
        super().__init__("budget exceeded")


class BudgetConfigMismatch(Exception):
    """The configured limit differs from the one stored for this tenant and period."""


class _Unaccountable(Exception):
    """An amount cannot be booked safely (bigint range, or an impossible counter state).
    The request stays `reserved`; nothing is refunded."""


class _KeyReadUntrusted(Exception):
    """The duplicate-key read cannot be trusted: the transaction is not READ COMMITTED, or the
    INSERT reported a conflict that the follow-up read cannot see. Fails closed (becomes
    LedgerUnavailable, no provider call); nothing was written."""


@dataclass(frozen=True, slots=True)
class StoredRequest:
    """The ledger row of an earlier request that used the same idempotency key. `state` is a
    ledger state only: `unconfirmed` is never stored."""

    request_id: str
    state: Literal["settled", "released", "unknown", "reserved"]
    model: str
    max_output_tokens: int  # the effective cap, as stored
    estimated_micro_usd: int
    settled_micro_usd: int | None
    uncertain_micro_usd: int | None
    pricing_version: str
    budget_period: date  # the row's own period, which can be an earlier month
    created_at: datetime


class IdempotentReplay(Exception):
    """The key exists with the same payload hash. Nothing was reserved or written and the
    provider must NOT be called: the caller answers from `record`."""

    def __init__(self, record: StoredRequest) -> None:
        self.record = record
        super().__init__("idempotent replay")


class IdempotencyKeyReused(Exception):
    """The key exists with a DIFFERENT payload hash (in any state). Nothing was written and
    the provider must not be called."""


@dataclass(frozen=True, slots=True)
class ReserveCommand:
    request_id: str
    tenant_id: str
    app_id: str
    key_id: str
    model: str
    provider: str
    pricing_version: str
    input_price_micro_usd_per_1k: int
    output_price_micro_usd_per_1k: int
    max_output_tokens: int
    input_bytes: int
    estimated_micro_usd: int
    budget_limit_micro_usd: int
    worker_id: str
    # Both set or both None. The hash is of the validated request (idempotency.payload_hash);
    # the ledger never sees the request content.
    idempotency_key: str | None = None
    payload_hash: str | None = None

    def __post_init__(self) -> None:
        if (self.idempotency_key is None) != (self.payload_hash is None):
            raise ValueError("idempotency_key and payload_hash are set together or not at all")


@dataclass(frozen=True, slots=True)
class Reservation:
    request_id: str
    tenant_id: str
    budget_period: date  # the period the reservation was made in; settle always uses it
    estimated_micro_usd: int
    created_at: datetime
    # The version stored on the row at reserve time. Only a fallback label for an unconfirmed
    # settle; a confirmed Settlement reports the version read from the row itself.
    pricing_version: str


@dataclass(frozen=True, slots=True)
class ReportedUsage:
    """Untrusted usage reported by a provider whose result was over a bound."""

    input_tokens: int
    output_tokens: int
    breach: Breach


@dataclass(frozen=True, slots=True)
class Settlement:
    """What the ledger shows after a settle attempt. `confirmed=False` means the final write
    could not be confirmed: the amounts are unknown and the state is reported as 'reserved'
    (the reservation or the settlement is in the database, whichever committed)."""

    state: Literal["settled", "released", "unknown", "reserved"]
    confirmed: bool
    budget_period: date
    estimated_micro_usd: int
    pricing_version: str  # the stored row's value, never the current configuration's
    settled_micro_usd: int | None = None
    uncertain_micro_usd: int | None = None


@dataclass(frozen=True, slots=True)
class UsageReport:
    tenant_id: str
    period: date
    budget_limit_micro_usd: int | None
    reserved_micro_usd: int
    settled_micro_usd: int
    uncertain_micro_usd: int
    requests: dict[str, int]

    @property
    def available_micro_usd(self) -> int | None:
        if self.budget_limit_micro_usd is None:
            return None
        return (
            self.budget_limit_micro_usd
            - self.reserved_micro_usd
            - self.settled_micro_usd
            - self.uncertain_micro_usd
        )


@dataclass(frozen=True, slots=True)
class _Plan:
    """The new row values and counter deltas of one transition."""

    state: str
    settled: int | None = None
    uncertain: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reported_input: int | None = None
    reported_output: int | None = None
    reported_cost: int | None = None
    breach: str | None = None
    anomaly: bool = False
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _Intent:
    kind: Literal["settle", "release", "unknown"]
    input_tokens: int = 0
    output_tokens: int = 0
    error_code: str | None = None
    reported: ReportedUsage | None = None


def _plan(intent: _Intent, estimated: int, in_price: int, out_price: int) -> _Plan:
    """Decide the row values for a transition. Pure; raises nothing for in-range inputs."""
    if intent.kind == "release":
        return _Plan("released", error_code=intent.error_code)

    reported = intent.reported
    if intent.kind == "settle":
        actual = cost_micro_usd(intent.input_tokens, intent.output_tokens, in_price, out_price)
        if fits_bigint(actual) and actual <= estimated:
            return _Plan(
                "settled",
                settled=actual,
                input_tokens=intent.input_tokens,
                output_tokens=intent.output_tokens,
            )
        # A "success" that costs more than its reservation should be impossible (the
        # orchestrator rejects over-bound usage first). Never settle it as ordinary: book it
        # like any other over-bound result.
        reported = ReportedUsage(intent.input_tokens, intent.output_tokens, "estimate_exceeded")

    if reported is None:
        return _Plan("unknown", uncertain=estimated, error_code=intent.error_code)
    cost = reported_cost_or_none(reported.input_tokens, reported.output_tokens, in_price, out_price)
    return _Plan(
        "unknown",
        uncertain=max(estimated, cost) if cost is not None else estimated,
        reported_input=reported.input_tokens if fits_bigint(reported.input_tokens) else None,
        reported_output=reported.output_tokens if fits_bigint(reported.output_tokens) else None,
        reported_cost=cost,
        breach=reported.breach,
        anomaly=cost is None or cost > estimated,
        error_code=intent.error_code,
    )


class Ledger:
    """`pool` is a public attribute on purpose: tests swap in a fault-injecting wrapper."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    # ------------------------------------------------------------------ reserve

    async def reserve(self, cmd: ReserveCommand) -> Reservation:
        """Transaction 1. Raises BudgetExceeded, BudgetConfigMismatch, LedgerUnavailable,
        IdempotentReplay or IdempotencyKeyReused; in every case the provider must not be
        called. Returns only after COMMIT succeeded.

        Idempotency (ADR 0002): once the period row is locked, an existing
        (tenant, idempotency key) is answered BEFORE any cost, budget, pricing or config
        rejection. The INSERT with ON CONFLICT DO NOTHING is the authoritative guard (the
        unique constraint spans periods); the one rejection that must run before it (an estimate
        that cannot be stored) first looks the key up under the same lock. Lock order stays
        period row -> request row, and no check is separated from its action by a gap."""
        committing = False
        try:
            async with self.pool.connection() as conn:
                await conn.execute(
                    f"INSERT INTO {_SCHEMA}.budget_periods (tenant_id, period_start, "
                    f"budget_limit_micro_usd) VALUES (%s, {_PERIOD_NOW}, %s) "
                    "ON CONFLICT (tenant_id, period_start) DO NOTHING",
                    (cmd.tenant_id, cmd.budget_limit_micro_usd),
                )
                # The per-tenant lock. Also serializes reserve against settle (lock order).
                cur = await conn.execute(
                    "SELECT period_start, budget_limit_micro_usd, reserved_micro_usd, "
                    f"settled_micro_usd, uncertain_micro_usd FROM {_SCHEMA}.budget_periods "
                    f"WHERE tenant_id = %s AND period_start = {_PERIOD_NOW} FOR UPDATE",
                    (cmd.tenant_id,),
                )
                period, limit, reserved, settled, uncertain = await cur.fetchone()
                if not fits_bigint(cmd.estimated_micro_usd):
                    # Cannot be stored, so it cannot reach the INSERT. An existing key still
                    # wins over this rejection (a pricing change must not break a replay).
                    await self._answer_existing_key(conn, cmd)
                    raise BudgetExceeded("insufficient")
                # FIRST statement that can be answered by an existing key: the unique
                # constraint spans periods, so a key stored in an earlier month conflicts too.
                # A concurrent holder of the key makes this wait for its COMMIT or ROLLBACK.
                cur = await conn.execute(
                    f"INSERT INTO {_SCHEMA}.requests (id, tenant_id, app_id, key_id, model, "
                    "provider, pricing_version, input_price_micro_usd_per_1k, "
                    "output_price_micro_usd_per_1k, budget_period, max_output_tokens, "
                    "input_bytes, state, estimated_micro_usd, worker_id, "
                    "idempotency_key, payload_hash) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'reserved', %s, %s, "
                    "%s, %s) "
                    "ON CONFLICT (tenant_id, idempotency_key) DO NOTHING "
                    "RETURNING created_at",
                    (
                        uuid.UUID(cmd.request_id),
                        cmd.tenant_id,
                        cmd.app_id,
                        cmd.key_id,
                        cmd.model,
                        cmd.provider,
                        cmd.pricing_version,
                        cmd.input_price_micro_usd_per_1k,
                        cmd.output_price_micro_usd_per_1k,
                        period,
                        cmd.max_output_tokens,
                        cmd.input_bytes,
                        cmd.estimated_micro_usd,
                        cmd.worker_id,
                        cmd.idempotency_key,
                        cmd.payload_hash,
                    ),
                )
                inserted = await cur.fetchone()
                if inserted is None:
                    # DO NOTHING fired: the key exists (a NULL key never conflicts). Answer
                    # from the stored row; nothing of this transaction is kept.
                    await self._answer_existing_key(conn, cmd, conflict=True)
                (created_at,) = inserted
                # Only now the rejections: a failed one rolls the inserted row back with it,
                # so a rejected request stores nothing and its key stays usable.
                if limit != cmd.budget_limit_micro_usd:
                    log.error("budget_config_mismatch", tenant_id=cmd.tenant_id)
                    raise BudgetConfigMismatch
                cur = await conn.execute(
                    f"SELECT EXISTS (SELECT 1 FROM {_SCHEMA}.requests WHERE tenant_id = %s "
                    "AND budget_period = %s AND state = 'unknown' AND usage_breach IS NOT NULL "
                    "AND (reported_cost_micro_usd IS NULL "
                    "OR reported_cost_micro_usd > uncertain_micro_usd))",
                    (cmd.tenant_id, period),
                )
                if (await cur.fetchone())[0]:
                    log.warning("reserve_rejected", tenant_id=cmd.tenant_id, reason="unaccounted")
                    raise BudgetExceeded("unaccounted_usage")
                # Python integers: no overflow however large the counters are.
                available = limit - reserved - settled - uncertain
                if cmd.estimated_micro_usd > available:
                    raise BudgetExceeded("insufficient")
                await conn.execute(
                    f"UPDATE {_SCHEMA}.budget_periods SET reserved_micro_usd = "
                    "reserved_micro_usd + %s WHERE tenant_id = %s AND period_start = %s",
                    (cmd.estimated_micro_usd, cmd.tenant_id, period),
                )
                committing = True
                await conn.commit()
                committing = False
        except (BudgetExceeded, BudgetConfigMismatch, IdempotentReplay, IdempotencyKeyReused):
            raise
        except Exception as exc:  # noqa: BLE001 - any ledger failure fails closed
            log.error(
                "reserve_failed",
                tenant_id=cmd.tenant_id,
                error_type=type(exc).__name__,
                commit_ambiguous=committing,
            )
            raise LedgerUnavailable(commit_ambiguous=committing) from None
        return Reservation(
            request_id=cmd.request_id,
            tenant_id=cmd.tenant_id,
            budget_period=period,
            estimated_micro_usd=cmd.estimated_micro_usd,
            created_at=created_at,
            pricing_version=cmd.pricing_version,
        )

    @staticmethod
    async def _answer_existing_key(conn, cmd: ReserveCommand, *, conflict: bool = False) -> None:
        """Inside the reserve transaction, with the period row locked.

        Looks up (tenant, key). If it exists: roll back, then raise IdempotencyKeyReused (the
        stored hash differs, checked BEFORE the stored state, so a different payload is
        reported in every state, `reserved` included) or IdempotentReplay. If it does not exist
        and `conflict` is False (the caller is only probing), returns. If it does not exist but
        the INSERT reported a conflict, something is wrong: fail closed (LedgerUnavailable via
        the caller), never reserve and never call the provider.
        """
        if cmd.idempotency_key is None:
            if conflict:  # a NULL key cannot conflict: unreachable, but never guess
                raise _KeyReadUntrusted
            return
        # The follow-up read must be a NEW snapshot, which only READ COMMITTED gives.
        cur = await conn.execute("SELECT current_setting('transaction_isolation')")
        if (await cur.fetchone())[0] != "read committed":
            log.error("reserve_isolation_unexpected", tenant_id=cmd.tenant_id)
            raise _KeyReadUntrusted
        cur = await conn.execute(
            "SELECT id, state, model, max_output_tokens, estimated_micro_usd, "
            "settled_micro_usd, uncertain_micro_usd, pricing_version, budget_period, "
            f"created_at, payload_hash FROM {_SCHEMA}.requests "
            "WHERE tenant_id = %s AND idempotency_key = %s",
            (cmd.tenant_id, cmd.idempotency_key),
        )
        row = await cur.fetchone()
        if row is None:
            if conflict:
                log.error("idempotency_conflict_row_missing", tenant_id=cmd.tenant_id)
                raise _KeyReadUntrusted
            return
        await conn.rollback()  # releases the period lock; nothing was written
        (request_id, state, model, max_tokens, estimated, settled, uncertain, version,
         period, created_at, stored_hash) = row  # fmt: skip
        if stored_hash != cmd.payload_hash:
            log.warning("idempotency_key_reused", tenant_id=cmd.tenant_id)
            raise IdempotencyKeyReused
        log.info("idempotent_replay", tenant_id=cmd.tenant_id, request_id=str(request_id), state=state)
        raise IdempotentReplay(
            StoredRequest(
                str(request_id), state, model, max_tokens, estimated, settled, uncertain,
                version, period, created_at,
            )  # fmt: skip
        )

    # ------------------------------------------------------------------ transitions

    async def settle(self, res: Reservation, input_tokens: int, output_tokens: int) -> Settlement:
        """Provider succeeded with in-bound usage: reserved -> settled (actual cost)."""
        return await self._finish(res, _Intent("settle", input_tokens, output_tokens))

    async def release(self, res: Reservation, error_code: str | None) -> Settlement:
        """Provider DEFINITIVELY did not bill: reserved -> released. Never use for ambiguity."""
        return await self._finish(res, _Intent("release", error_code=error_code))

    async def mark_unknown(
        self,
        res: Reservation,
        error_code: str | None,
        reported: ReportedUsage | None = None,
    ) -> Settlement:
        """Outcome ambiguous: reserved -> unknown. The reservation moves to `uncertain`
        (at least the estimate; more if over-bound reported usage costs more)."""
        return await self._finish(res, _Intent("unknown", error_code=error_code, reported=reported))

    async def _finish(self, res: Reservation, intent: _Intent) -> Settlement:
        """Apply the transition, retrying only this transaction. Never raises for a database
        problem: an unconfirmed result is returned instead (the reservation stays counted)."""
        for attempt in range(SETTLE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_BACKOFF_SECONDS[attempt])
                try:  # the database row is the truth: did a previous attempt commit?
                    seen = await self._read_back(res)
                except Exception as exc:  # noqa: BLE001
                    log.warning("settle_readback_failed", error_type=type(exc).__name__)
                    seen = None
                if seen is not None and seen.state != "reserved":
                    return seen
            try:
                result = await self._attempt(res, intent)
            except _Unaccountable:
                log.error("ledger_unaccountable", request_id=res.request_id, tenant_id=res.tenant_id)
                return self._unconfirmed(res)
            except Exception as exc:  # noqa: BLE001 - includes an ambiguous COMMIT
                log.warning(
                    "settle_attempt_failed", attempt=attempt + 1, error_type=type(exc).__name__
                )
                continue
            if result is not None:
                return result
            # The guarded update found a non-reserved row: someone finished it already.
            try:
                seen = await self._read_back(res)
            except Exception as exc:  # noqa: BLE001
                log.warning("settle_readback_failed", error_type=type(exc).__name__)
                continue
            if seen is not None and seen.state != "reserved":
                return seen
        log.error("settle_unconfirmed", request_id=res.request_id, tenant_id=res.tenant_id)
        return self._unconfirmed(res)

    @staticmethod
    def _unconfirmed(res: Reservation) -> Settlement:
        return Settlement(
            "reserved", False, res.budget_period, res.estimated_micro_usd, res.pricing_version
        )

    async def _attempt(self, res: Reservation, intent: _Intent) -> Settlement | None:
        """One settle transaction. Returns the Settlement it committed, or None if the request
        was no longer `reserved`. Raises on any database error (the caller retries)."""
        async with self.pool.connection() as conn:
            # Lock order: the period row stored on the reservation, never now()'s period.
            cur = await conn.execute(
                "SELECT reserved_micro_usd, settled_micro_usd, uncertain_micro_usd "
                f"FROM {_SCHEMA}.budget_periods WHERE tenant_id = %s AND period_start = %s "
                "FOR UPDATE",
                (res.tenant_id, res.budget_period),
            )
            counters = await cur.fetchone()
            if counters is None:
                raise _Unaccountable
            reserved, settled, uncertain = counters
            # The row must be the one this reservation describes: same tenant and period as
            # the period row locked above. The state is checked in Python, not in the WHERE,
            # so "already finished" (read it back) differs from "not this reservation's row".
            cur = await conn.execute(
                "SELECT state, estimated_micro_usd, input_price_micro_usd_per_1k, "
                f"output_price_micro_usd_per_1k, pricing_version FROM {_SCHEMA}.requests "
                "WHERE id = %s AND tenant_id = %s AND budget_period = %s FOR UPDATE",
                (uuid.UUID(res.request_id), res.tenant_id, res.budget_period),
            )
            row = await cur.fetchone()
            if row is None:
                raise _Unaccountable  # no such request for this tenant and period: touch nothing
            state, estimated, in_price, out_price, pricing_version = row
            if state != "reserved":
                await conn.rollback()
                return None  # someone finished it already; the caller reads the result back
            plan = _plan(intent, estimated, in_price, out_price)

            new_settled = settled + (plan.settled or 0)
            new_uncertain = uncertain + (plan.uncertain or 0)
            if plan.uncertain is not None and plan.uncertain > estimated:
                if not fits_bigint(new_uncertain):
                    # The reported cost does not fit next to the existing counter: book the
                    # reservation itself. The row records the reported cost and, because it
                    # then exceeds what was booked, reserve fails closed for this period.
                    plan = replace(plan, uncertain=estimated, anomaly=True)
                    new_uncertain = uncertain + estimated
            if reserved < estimated or not (fits_bigint(new_settled) and fits_bigint(new_uncertain)):
                raise _Unaccountable  # leave the reservation exactly as it is

            cur = await conn.execute(
                f"UPDATE {_SCHEMA}.requests SET state = %s, settled_micro_usd = %s, "
                "input_tokens = %s, output_tokens = %s, uncertain_micro_usd = %s, "
                "reported_input_tokens = %s, reported_output_tokens = %s, "
                "reported_cost_micro_usd = %s, usage_breach = %s, cost_anomaly = %s, "
                "error_code = %s, finished_at = now() "
                "WHERE id = %s AND tenant_id = %s AND budget_period = %s "
                "AND state = 'reserved' RETURNING id",
                (
                    plan.state,
                    plan.settled,
                    plan.input_tokens,
                    plan.output_tokens,
                    plan.uncertain,
                    plan.reported_input,
                    plan.reported_output,
                    plan.reported_cost,
                    plan.breach,
                    plan.anomaly,
                    plan.error_code,
                    uuid.UUID(res.request_id),
                    res.tenant_id,
                    res.budget_period,
                ),
            )
            if await cur.fetchone() is None:
                await conn.rollback()
                return None
            # Counters change only because the guarded update above returned a row, and in
            # the same transaction.
            await conn.execute(
                f"UPDATE {_SCHEMA}.budget_periods SET reserved_micro_usd = "
                "reserved_micro_usd - %s, settled_micro_usd = settled_micro_usd + %s, "
                "uncertain_micro_usd = uncertain_micro_usd + %s "
                "WHERE tenant_id = %s AND period_start = %s",
                (
                    estimated,
                    plan.settled or 0,
                    plan.uncertain or 0,
                    res.tenant_id,
                    res.budget_period,
                ),
            )
            await conn.commit()  # if this raises the outcome is ambiguous: the caller reads back
        return Settlement(
            plan.state,  # type: ignore[arg-type]
            True,
            res.budget_period,
            estimated,
            pricing_version,
            settled_micro_usd=plan.settled,
            uncertain_micro_usd=plan.uncertain,
        )

    async def _read_back(self, res: Reservation) -> Settlement | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT state, estimated_micro_usd, settled_micro_usd, uncertain_micro_usd, "
                f"budget_period, pricing_version FROM {_SCHEMA}.requests "
                "WHERE id = %s AND tenant_id = %s AND budget_period = %s",
                (uuid.UUID(res.request_id), res.tenant_id, res.budget_period),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        state, estimated, settled, uncertain, period, pricing_version = row
        if state == "reserved":
            return Settlement("reserved", True, period, estimated, pricing_version)
        return Settlement(state, True, period, estimated, pricing_version, settled, uncertain)

    # ------------------------------------------------------------------ usage

    async def usage(self, tenant_id: str, period: date | None) -> UsageReport:
        """One statement, so one snapshot. Reads only the given tenant's rows."""
        try:
            async with self.pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT d.period_start, p.budget_limit_micro_usd, "
                    "COALESCE(p.reserved_micro_usd, 0), COALESCE(p.settled_micro_usd, 0), "
                    "COALESCE(p.uncertain_micro_usd, 0), "
                    "c.n_reserved, c.n_settled, c.n_released, c.n_unknown "
                    f"FROM (SELECT COALESCE(%s::date, {_PERIOD_NOW}) AS period_start) d "
                    f"LEFT JOIN {_SCHEMA}.budget_periods p "
                    "ON p.tenant_id = %s AND p.period_start = d.period_start "
                    "CROSS JOIN LATERAL ("
                    "SELECT count(*) FILTER (WHERE state = 'reserved') AS n_reserved, "
                    "count(*) FILTER (WHERE state = 'settled') AS n_settled, "
                    "count(*) FILTER (WHERE state = 'released') AS n_released, "
                    "count(*) FILTER (WHERE state = 'unknown') AS n_unknown "
                    f"FROM {_SCHEMA}.requests r WHERE r.tenant_id = %s "
                    "AND r.budget_period = d.period_start) c",
                    (period, tenant_id, tenant_id),
                )
                row = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001
            log.error("usage_failed", error_type=type(exc).__name__)
            raise LedgerUnavailable from None
        start, limit, reserved, settled, uncertain, n_res, n_set, n_rel, n_unk = row
        return UsageReport(
            tenant_id=tenant_id,
            period=start,
            budget_limit_micro_usd=limit,
            reserved_micro_usd=reserved,
            settled_micro_usd=settled,
            uncertain_micro_usd=uncertain,
            requests={
                "reserved": n_res,
                "settled": n_set,
                "released": n_rel,
                "unknown": n_unk,
            },
        )


__all__ = [
    "BIGINT_MAX",
    "SETTLE_ATTEMPTS",
    "BudgetConfigMismatch",
    "BudgetExceeded",
    "IdempotencyKeyReused",
    "IdempotentReplay",
    "Ledger",
    "LedgerUnavailable",
    "ReportedUsage",
    "ReserveCommand",
    "Reservation",
    "Settlement",
    "StoredRequest",
    "UsageReport",
]
