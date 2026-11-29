"""PostgreSQL connection pool and readiness check (runtime role only).

The configured bounds are: connection establishment (`connect_timeout`), acquiring a pooled
connection (the pool timeout), each individual lock wait (`lock_timeout`), each individual SQL
statement (`statement_timeout`; the last two are connection startup options, see
`connection_options`) and the readiness query. They apply one wait or one statement at a time.
They are not a request deadline (a request runs several statements, may acquire connections more
than once and may retry settlement), and they do not bound a network stall.

The pool opens in the background, so the process starts and stays alive (liveness) while the
database is down. Requests that need the database fail closed; /readyz reports not ready.
"""

from __future__ import annotations

import asyncio

import structlog
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import AsyncConnectionPool

from llm_gateway.config import Settings

log = structlog.get_logger("llm_gateway.db")


def connection_options(database_url: str, lock_timeout_ms: int, statement_timeout_ms: int) -> str:
    """The libpq `options` value for every runtime connection.

    Any `options` already in the URL are kept, and the gateway's timeouts are appended AFTER
    them: PostgreSQL applies `-c` settings in order, so ours win over a conflicting
    `-c lock_timeout=...` in the URL. The two numbers are validated integers (Settings), so
    nothing user-controlled is interpolated. A URL that cannot be parsed contributes nothing and
    is not mentioned (it would contain credentials); the connection attempt fails as before.
    """
    try:
        existing = str(conninfo_to_dict(database_url).get("options") or "").strip()
    except Exception:  # noqa: BLE001 - never put the URL in an error
        existing = ""
    ours = f"-c lock_timeout={int(lock_timeout_ms)} -c statement_timeout={int(statement_timeout_ms)}"
    return f"{existing} {ours}" if existing else ours


class Database:
    def __init__(self, settings: Settings) -> None:
        self._readiness_timeout = settings.readiness_timeout_seconds
        url = settings.database_url.get_secret_value()
        self.pool = AsyncConnectionPool(
            conninfo=url,
            min_size=settings.db_pool_min_size,
            max_size=settings.db_pool_max_size,
            timeout=settings.db_pool_timeout_seconds,
            # Validate a pooled connection before handing it out, so connections broken by a
            # database restart are replaced instead of failing the next request.
            check=AsyncConnectionPool.check_connection,
            kwargs={
                "connect_timeout": settings.db_connect_timeout_seconds,
                "application_name": "llm-gateway",
                # Lock and statement waits are bounded on every connection this pool creates
                # (first, additional and replacement ones). Migrations use their own settings.
                "options": connection_options(
                    url, settings.db_lock_timeout_ms, settings.db_statement_timeout_ms
                ),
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
