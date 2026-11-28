"""An in-memory stand-in for the ledger, for orchestration tests that need no database.

It records every call in order, so tests can assert what the orchestrator wrote and in which
sequence relative to the provider call. The real ledger is tested on PostgreSQL.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

from llm_gateway.ledger import ReportedUsage, Reservation, ReserveCommand, Settlement

PERIOD = date(2026, 11, 1)


class FakeLedger:
    def __init__(self) -> None:
        self.calls: list[tuple] = []  # ("reserve", cmd) | ("settle", ...) | ...
        self.reserve_error: Exception | None = None
        self.write_delay = 0.0  # makes a write slow, so cancellation can arrive during it
        self.unconfirmed = False
        # Simulates a stored row whose pricing version differs from the CURRENT configuration
        # (e.g. the config was reloaded between reserve and settle). None = what was reserved.
        self.row_pricing_version: str | None = None
        # Makes settle() come back CONFIRMED as `unknown` (what the real ledger does when a
        # success costs more than its reservation), instead of `settled`.
        self.settle_confirms_unknown = False

    @property
    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    async def reserve(self, cmd: ReserveCommand) -> Reservation:
        self.calls.append(("reserve", cmd))
        if self.reserve_error is not None:
            raise self.reserve_error
        return Reservation(
            cmd.request_id,
            cmd.tenant_id,
            PERIOD,
            cmd.estimated_micro_usd,
            datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc),
            self.row_pricing_version or cmd.pricing_version,
        )

    async def _result(self, res: Reservation, state: str, **amounts) -> Settlement:
        if self.write_delay:
            await asyncio.sleep(self.write_delay)
        if self.unconfirmed:
            return Settlement(
                "reserved", False, res.budget_period, res.estimated_micro_usd, res.pricing_version
            )
        return Settlement(
            state,
            True,
            res.budget_period,
            res.estimated_micro_usd,
            res.pricing_version,
            **amounts,
        )

    async def settle(self, res: Reservation, input_tokens: int, output_tokens: int) -> Settlement:
        self.calls.append(("settle", res, input_tokens, output_tokens))
        if self.settle_confirms_unknown:
            return await self._result(
                res, "unknown", uncertain_micro_usd=res.estimated_micro_usd
            )
        return await self._result(res, "settled", settled_micro_usd=1)

    async def release(self, res: Reservation, error_code: str | None) -> Settlement:
        self.calls.append(("release", res, error_code))
        return await self._result(res, "released")

    async def mark_unknown(
        self, res: Reservation, error_code: str | None, reported: ReportedUsage | None = None
    ) -> Settlement:
        self.calls.append(("unknown", res, error_code, reported))
        return await self._result(res, "unknown", uncertain_micro_usd=res.estimated_micro_usd)
