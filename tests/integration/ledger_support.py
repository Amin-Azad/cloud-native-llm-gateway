"""Helpers for the ledger tests: seeding through the MIGRATION role (the runtime role cannot
write arbitrary rows), the counter invariant, a fault-injecting pool, and a ledger runner.

Fault injection happens in the database layer (a wrapper around the real pool), never with
real network cuts (ADR 0002). `FaultPool` implements only what `Ledger` uses:
`connection()` yielding an object with `execute`, `commit` and `rollback`.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import date

import psycopg
from psycopg_pool import AsyncConnectionPool

from llm_gateway.ledger import Ledger

CONFIG_LIMIT_MICRO_USD = {"demo-retail": 5_000_000, "demo-docs": 500_000}
IN_PRICE, OUT_PRICE = 500, 1500  # mock-small, config/models.yaml
BIGINT_MAX = 2**63 - 1


def current_period(pg) -> date:
    """The UTC month start as PostgreSQL computes it (what the ledger uses)."""
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        (period,) = conn.execute(
            "SELECT date_trunc('month', now() AT TIME ZONE 'UTC')::date"
        ).fetchone()
    return period


def previous_period(pg) -> date:
    p = current_period(pg)
    return date(p.year - 1, 12, 1) if p.month == 1 else date(p.year, p.month - 1, 1)


def seed_period(pg, tenant, period, *, limit=None, reserved=0, settled=0, uncertain=0) -> None:
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO llm_gateway.budget_periods (tenant_id, period_start, "
            "budget_limit_micro_usd, reserved_micro_usd, settled_micro_usd, uncertain_micro_usd) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (tenant, period, limit or CONFIG_LIMIT_MICRO_USD[tenant], reserved, settled, uncertain),
        )


def seed_reserved_request(
    pg, key, tenant, app, period, estimated, *, count=True, pricing_version="mock-2026-11"
) -> str:
    """A `reserved` request in `period`. With count=True the period row (created if missing)
    also counts it, which is what a real reservation does."""
    request_id = uuid.uuid4()
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        if count:
            conn.execute(
                "INSERT INTO llm_gateway.budget_periods (tenant_id, period_start, "
                "budget_limit_micro_usd, reserved_micro_usd) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, period_start) DO UPDATE SET "
                "reserved_micro_usd = llm_gateway.budget_periods.reserved_micro_usd + %s",
                (tenant, period, CONFIG_LIMIT_MICRO_USD[tenant], estimated, estimated),
            )
        conn.execute(
            "INSERT INTO llm_gateway.requests (id, tenant_id, app_id, key_id, model, provider, "
            "pricing_version, input_price_micro_usd_per_1k, output_price_micro_usd_per_1k, "
            "budget_period, max_output_tokens, input_bytes, state, estimated_micro_usd, "
            "worker_id) VALUES (%s, %s, %s, %s, 'mock-small', 'mock', %s, %s, %s, "
            "%s, 10, 10, 'reserved', %s, 'seed')",
            (
                request_id, tenant, app, key.key_id, pricing_version, IN_PRICE, OUT_PRICE,
                period, estimated,
            ),  # fmt: skip
        )
    return str(request_id)


def seed_keyed_request(
    pg,
    key,
    tenant,
    app,
    period,
    *,
    idem_key,
    payload_hash,
    state="reserved",
    estimated=1000,
    settled=400,
    uncertain=1000,
    pricing_version="mock-2026-11",
    model="mock-small",
    max_output_tokens=10,
) -> str:
    """A request row with an idempotency key, in the given state and period, with the period's
    counters moved exactly as the real ledger would (so the counter invariant holds)."""
    request_id = uuid.uuid4()
    shape = {
        "reserved": ("NULL, NULL, NULL, NULL, NULL", 0, 0),
        "settled": ("%(settled)s, 3, 5, NULL, now()", settled, 0),
        "released": ("NULL, NULL, NULL, NULL, now()", 0, 0),
        "unknown": ("NULL, NULL, NULL, %(uncertain)s, now()", 0, uncertain),
    }
    columns_sql, add_settled, add_uncertain = shape[state]
    add_reserved = estimated if state == "reserved" else 0
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO llm_gateway.budget_periods (tenant_id, period_start, "
            "budget_limit_micro_usd, reserved_micro_usd, settled_micro_usd, uncertain_micro_usd) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, period_start) DO UPDATE SET "
            "reserved_micro_usd = llm_gateway.budget_periods.reserved_micro_usd + %s, "
            "settled_micro_usd = llm_gateway.budget_periods.settled_micro_usd + %s, "
            "uncertain_micro_usd = llm_gateway.budget_periods.uncertain_micro_usd + %s",
            (
                tenant, period, CONFIG_LIMIT_MICRO_USD[tenant], add_reserved, add_settled,
                add_uncertain, add_reserved, add_settled, add_uncertain,
            ),  # fmt: skip
        )
        conn.execute(
            "INSERT INTO llm_gateway.requests (id, tenant_id, app_id, key_id, model, provider, "
            "pricing_version, input_price_micro_usd_per_1k, output_price_micro_usd_per_1k, "
            "budget_period, max_output_tokens, input_bytes, state, estimated_micro_usd, "
            "worker_id, idempotency_key, payload_hash, settled_micro_usd, input_tokens, "
            "output_tokens, uncertain_micro_usd, finished_at) "
            "VALUES (%(id)s, %(tenant)s, %(app)s, %(key)s, %(model)s, 'mock', %(version)s, "
            "500, 1500, %(period)s, %(cap)s, 10, %(state)s, %(estimated)s, 'seed', "
            f"%(idem)s, %(hash)s, {columns_sql})",
            {
                "id": request_id, "tenant": tenant, "app": app, "key": key.key_id,
                "model": model, "version": pricing_version, "period": period,
                "cap": max_output_tokens, "state": state, "estimated": estimated,
                "idem": idem_key, "hash": payload_hash, "settled": settled,
                "uncertain": uncertain,
            },
        )  # fmt: skip
    return str(request_id)


def fetch_rows(pg, sql: str, params=()):
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        return conn.execute(sql, params).fetchall()


def request_row(pg, request_id: str) -> dict:
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        cur = conn.execute("SELECT * FROM llm_gateway.requests WHERE id = %s", (request_id,))
        names = [c.name for c in cur.description]
        row = cur.fetchone()
    return dict(zip(names, row, strict=True)) if row else {}


def all_requests(pg) -> list[dict]:
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        cur = conn.execute("SELECT * FROM llm_gateway.requests ORDER BY created_at")
        names = [c.name for c in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def counters(pg, tenant, period=None) -> dict:
    period = period or current_period(pg)
    rows = fetch_rows(
        pg,
        "SELECT reserved_micro_usd, settled_micro_usd, uncertain_micro_usd, "
        "budget_limit_micro_usd FROM llm_gateway.budget_periods "
        "WHERE tenant_id = %s AND period_start = %s",
        (tenant, period),
    )
    assert rows, f"no budget_periods row for {tenant} {period}"
    r, s, u, limit = rows[0]
    return {"reserved": r, "settled": s, "uncertain": u, "limit": limit}


def counter_mismatches(pg) -> list[str]:
    """The accounting invariant: each counter equals the sum of its rows, per tenant and period
    - reserved = sum(estimated) of `reserved` rows, settled = sum(settled) of `settled` rows,
    uncertain = sum(uncertain) of `unknown` rows. Returns a description of every violation."""
    rows = fetch_rows(
        pg,
        "SELECT p.tenant_id, p.period_start, p.reserved_micro_usd, p.settled_micro_usd, "
        "p.uncertain_micro_usd, "
        "COALESCE((SELECT sum(estimated_micro_usd) FROM llm_gateway.requests r "
        "  WHERE r.tenant_id = p.tenant_id AND r.budget_period = p.period_start "
        "  AND r.state = 'reserved'), 0), "
        "COALESCE((SELECT sum(settled_micro_usd) FROM llm_gateway.requests r "
        "  WHERE r.tenant_id = p.tenant_id AND r.budget_period = p.period_start "
        "  AND r.state = 'settled'), 0), "
        "COALESCE((SELECT sum(uncertain_micro_usd) FROM llm_gateway.requests r "
        "  WHERE r.tenant_id = p.tenant_id AND r.budget_period = p.period_start "
        "  AND r.state = 'unknown'), 0) "
        "FROM llm_gateway.budget_periods p",
    )
    bad = []
    for tenant, period, res, sett, unc, sum_res, sum_sett, sum_unc in rows:
        for name, counter, total in (
            ("reserved", res, sum_res),
            ("settled", sett, sum_sett),
            ("uncertain", unc, sum_unc),
        ):
            if counter != total:
                bad.append(f"{tenant} {period} {name}: counter {counter} != rows {total}")
    return bad


# --------------------------------------------------------------------------- fault injection


class FaultConnection:
    """Wraps a real psycopg async connection. `commit()` can misbehave on chosen calls."""

    def __init__(self, conn, pool: "FaultPool") -> None:
        self._conn = conn
        self._pool = pool

    async def execute(self, *args, **kwargs):
        return await self._conn.execute(*args, **kwargs)

    async def rollback(self):
        return await self._conn.rollback()

    async def commit(self):
        mode = self._pool.next_commit_mode()
        if mode == "commit_then_raise":  # the transaction IS committed, the caller never knows
            await self._conn.commit()
            raise psycopg.OperationalError("connection lost during COMMIT")
        if mode == "rollback_then_raise":  # the transaction is NOT committed
            await self._conn.rollback()
            raise psycopg.OperationalError("connection lost during COMMIT")
        return await self._conn.commit()


class FaultPool:
    """`commit_modes` maps the 1-based number of the commit (counted over this pool) to a mode:
    'commit_then_raise' | 'rollback_then_raise'. `always` applies to every commit from that
    number on. `fail_connections_from` makes `connection()` raise from that call on."""

    def __init__(
        self,
        real,
        *,
        commit_modes: dict[int, str] | None = None,
        always: tuple[int, str] | None = None,
        fail_connections_from: int | None = None,
    ) -> None:
        self._real = real
        self._modes = commit_modes or {}
        self._always = always
        self._fail_from = fail_connections_from
        self.commits = 0
        self.connections = 0

    def next_commit_mode(self) -> str | None:
        self.commits += 1
        if self._always and self.commits >= self._always[0]:
            return self._always[1]
        return self._modes.get(self.commits)

    @asynccontextmanager
    async def connection(self):
        self.connections += 1
        if self._fail_from is not None and self.connections >= self._fail_from:
            raise psycopg.OperationalError("database unreachable")
        async with self._real.connection() as conn:
            yield FaultConnection(conn, self)


# --------------------------------------------------------------------------- async runner


async def wait_event(event: asyncio.Event, what: str, timeout: float = 10) -> None:
    """Wait for a test event, but fail with a clear message instead of hanging the run."""
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except TimeoutError:
        raise AssertionError(f"timed out after {timeout}s waiting for {what}") from None


def run_with_ledger(pg, fn, *, max_size: int = 4):
    """Run `async fn(ledger, pool)` against the real test database with the RUNTIME role."""

    async def main():
        pool = AsyncConnectionPool(
            pg.runtime, min_size=1, max_size=max_size, open=False, kwargs={"connect_timeout": 3}
        )
        await pool.open(wait=True, timeout=10)
        try:
            return await fn(Ledger(pool), pool)
        finally:
            await pool.close()

    return asyncio.run(main())
