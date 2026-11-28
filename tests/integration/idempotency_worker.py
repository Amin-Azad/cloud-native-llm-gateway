"""Helper PROCESS for the idempotency concurrency tests:
`python -m tests.integration.idempotency_worker <mode> <go-file> ...`.

Same protocol as settle_worker.py (CLAUDE.md: independent connections, at least two processes):
the runtime-role URL arrives in the environment, the process prints "ready", waits for the
go-file (bounded), does its work and prints one JSON line.

Mode `generate <app> <tenant> <key_id> <variant> <count> <key_prefix>`: runs `count` requests
through GenerateService (reserve -> provider -> settle) with the idempotency key
"<key_prefix>-<i>". `variant` picks the input text ("x" or "y"), so two workers can send the
same key with the same or with different payloads. The provider is a test double that appends
ONE LINE to the shared call log (O_APPEND) per call and sleeps WORKER_PROVIDER_DELAY seconds, so
the two processes' requests overlap. It never reads the prompt for behaviour.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from psycopg_pool import AsyncConnectionPool

from llm_gateway.auth import Principal
from llm_gateway.config import load_config
from llm_gateway.generate import GenerateCommand, GenerateService
from llm_gateway.ledger import (
    BudgetExceeded,
    IdempotencyKeyReused,
    Ledger,
    LedgerUnavailable,
)
from llm_gateway.providers import Outcome, ProviderResult

REPO_ROOT = Path(__file__).resolve().parents[2]


class LoggedProvider:
    """One appended line per call: the shared evidence of how many provider calls happened."""

    def __init__(self, log_path: str, delay: float) -> None:
        self._path, self._delay = log_path, delay

    async def generate(self, request):
        fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, f"call pid={os.getpid()}\n".encode())
        finally:
            os.close(fd)
        await asyncio.sleep(self._delay)
        return ProviderResult(Outcome.SUCCESS, "ok", 1, 1)


async def _generate(ledger: Ledger, argv: list[str]) -> dict:
    app, tenant, key_id, variant, count, prefix = argv
    service = GenerateService(
        load_config(REPO_ROOT / "config"),
        {"mock": LoggedProvider(os.environ["WORKER_CALL_LOG"], float(os.environ["WORKER_PROVIDER_DELAY"]))},
        10,
        ledger=ledger,
        worker_id=f"idem-worker-{os.getpid()}",
        pending=set(),
    )
    results = []
    for i in range(int(count)):
        command = GenerateCommand(
            Principal(key_id, app, tenant), "mock-small", f"input-{variant}", 256, f"{prefix}-{i}"
        )
        try:
            r = await service.run(command)
            results.append(f"replay:{r.cost.state}" if r.replayed else f"ran:{r.outcome.value}")
        except IdempotencyKeyReused:
            results.append("reused")
        except BudgetExceeded:
            results.append("budget_exceeded")
        except LedgerUnavailable:
            results.append("ledger_unavailable")
    return {"pid": os.getpid(), "results": results}


async def main(argv: list[str]) -> None:
    mode, go_file = argv[0], Path(argv[1])
    pool = AsyncConnectionPool(
        os.environ["WORKER_DATABASE_URL"], min_size=1, max_size=4, open=False,
        # A TEST-worker setting only: a transaction stuck behind another one fails instead of
        # waiting forever.
        kwargs={"connect_timeout": 5, "options": "-c lock_timeout=10000"},
    )  # fmt: skip
    await pool.open(wait=True, timeout=15)
    try:
        ledger = Ledger(pool)
        print("ready", flush=True)
        go_deadline = time.monotonic() + float(os.environ.get("WORKER_GO_TIMEOUT", "20"))
        while not go_file.exists():
            if time.monotonic() > go_deadline:
                raise SystemExit("worker was never released (go-file wait timed out)")
            await asyncio.sleep(0.002)
        if mode != "generate":
            raise SystemExit(f"unknown mode {mode!r}")
        print(json.dumps(await _generate(ledger, argv[2:8])), flush=True)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
    sys.exit(0)
