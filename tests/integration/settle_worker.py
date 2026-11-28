"""Helper PROCESS for the concurrency tests: run as `python -m tests.integration.settle_worker`.

CLAUDE.md requires concurrency tests to use independent database connections and at least two
gateway processes: each test starts two of these, every one with its own connection pool in
its own OS process. The runtime-role URL arrives in the environment (never in argv). Each
process prints "ready", waits for the go-file, then does its work and prints one JSON line.

Modes:
  settle  <request_id> <tenant> <period> <estimated> <in_tokens> <out_tokens>
  unknown <request_id> <tenant> <period> <estimated>
  cycle   <tenant> <app> <key_id> <rounds>      reserve, then settle / release / unknown
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

from psycopg_pool import AsyncConnectionPool

from llm_gateway.ledger import (
    BudgetExceeded,
    Ledger,
    LedgerUnavailable,
    Reservation,
    ReserveCommand,
    estimate_micro_usd,
)

IN_PRICE, OUT_PRICE = 500, 1500


def _reservation(request_id: str, tenant: str, period: str, estimated: str) -> Reservation:
    return Reservation(
        request_id,
        tenant,
        date.fromisoformat(period),
        int(estimated),
        datetime.now(timezone.utc),
        "mock-2026-11",
    )


async def _cycle(ledger: Ledger, tenant: str, app: str, key_id: str, rounds: int) -> dict:
    seen: Counter = Counter()
    for i in range(rounds):
        cap = 20
        cmd = ReserveCommand(
            request_id=str(uuid.uuid4()),
            tenant_id=tenant,
            app_id=app,
            key_id=key_id,
            model="mock-small",
            provider="mock",
            pricing_version="mock-2026-11",
            input_price_micro_usd_per_1k=IN_PRICE,
            output_price_micro_usd_per_1k=OUT_PRICE,
            max_output_tokens=cap,
            input_bytes=10,
            estimated_micro_usd=estimate_micro_usd(10, cap, IN_PRICE, OUT_PRICE),
            budget_limit_micro_usd=int(os.environ["WORKER_BUDGET_LIMIT"]),
            worker_id=f"worker-{os.getpid()}",
        )
        try:
            res = await ledger.reserve(cmd)
        except BudgetExceeded:
            seen["budget_exceeded"] += 1
            continue
        except LedgerUnavailable:  # a deadlock or lock failure would surface here
            seen["errors"] += 1
            continue
        kind = i % 3
        if kind == 0:
            st = await ledger.settle(res, 3, 7)
        elif kind == 1:
            st = await ledger.release(res, "mock_failed")
        else:
            st = await ledger.mark_unknown(res, "mock_unknown")
        seen[f"{st.state}:{st.confirmed}"] += 1
    return dict(seen)


async def main(argv: list[str]) -> None:
    mode, go_file = argv[0], Path(argv[1])
    pool = AsyncConnectionPool(
        os.environ["WORKER_DATABASE_URL"], min_size=1, max_size=4, open=False,
        # lock_timeout is a TEST-worker setting only (never production configuration): a
        # transaction stuck behind another one fails with LockNotAvailable instead of waiting.
        kwargs={
            "connect_timeout": 5,
            "options": f"-c lock_timeout={int(os.environ.get('WORKER_LOCK_TIMEOUT_MS', '10000'))}",
        },
    )
    await pool.open(wait=True, timeout=15)
    try:
        ledger = Ledger(pool)
        print("ready", flush=True)
        go_deadline = time.monotonic() + float(os.environ.get("WORKER_GO_TIMEOUT", "20"))
        while not go_file.exists():
            if time.monotonic() > go_deadline:
                raise SystemExit("worker was never released (go-file wait timed out)")
            await asyncio.sleep(0.002)
        if mode == "settle":
            request_id, tenant, period, estimated, in_tok, out_tok = argv[2:8]
            st = await ledger.settle(
                _reservation(request_id, tenant, period, estimated), int(in_tok), int(out_tok)
            )
            result = {"state": st.state, "confirmed": st.confirmed}
        elif mode == "unknown":
            request_id, tenant, period, estimated = argv[2:6]
            st = await ledger.mark_unknown(
                _reservation(request_id, tenant, period, estimated), "mock_unknown"
            )
            result = {"state": st.state, "confirmed": st.confirmed}
        elif mode == "cycle":
            tenant, app, key_id, rounds = argv[2:6]
            result = await _cycle(ledger, tenant, app, key_id, int(rounds))
        else:
            raise SystemExit(f"unknown mode {mode!r}")
        print(json.dumps(result), flush=True)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
    sys.exit(0)
