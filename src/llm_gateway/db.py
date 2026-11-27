"""PostgreSQL connection pool and readiness check (runtime role only).

Every wait is bounded: TCP connect, waiting for a pooled connection, and the readiness query.
The pool opens in the background, so the process starts and stays alive (liveness) while the
database is down. Requests that need the database fail closed; /readyz reports not ready.
"""

from __future__ import annotations

import asyncio

import structlog
from psycopg_pool import AsyncConnectionPool

from llm_gateway.config import Settings

log = structlog.get_logger("llm_gateway.db")


class Database:
    def __init__(self, settings: Settings) -> None:
        self._readiness_timeout = settings.readiness_timeout_seconds
        self.pool = AsyncConnectionPool(
            conninfo=settings.database_url.get_secret_value(),
            min_size=settings.db_pool_min_size,
            max_size=settings.db_pool_max_size,
            timeout=settings.db_pool_timeout_seconds,
            # Validate a pooled connection before handing it out, so connections broken by a
            # database restart are replaced instead of failing the next request.
            check=AsyncConnectionPool.check_connection,
            kwargs={
                "connect_timeout": settings.db_connect_timeout_seconds,
                "application_name": "llm-gateway",
            },
            open=False,
            name="llm-gateway",
        )

    async def open(self) -> None:
        await self.pool.open(wait=False)

    async def close(self) -> None:
        await self.pool.close()

    async def is_ready(self) -> bool:
        try:
            async with asyncio.timeout(self._readiness_timeout):
                async with self.pool.connection(timeout=self._readiness_timeout) as conn:
                    await conn.execute("SELECT 1")
            return True
        except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
            log.warning("database_not_ready", error_type=type(exc).__name__)
            return False
