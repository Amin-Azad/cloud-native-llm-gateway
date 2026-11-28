"""Application factory."""

from __future__ import annotations

import asyncio
import os
import socket
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from llm_gateway import __version__
from llm_gateway.api import health, v1
from llm_gateway.api.errors import error_response
from llm_gateway.auth import Authenticator
from llm_gateway.config import GatewayConfig, Settings, load_config
from llm_gateway.db import Database
from llm_gateway.generate import GenerateService
from llm_gateway.ledger import Ledger
from llm_gateway.log import RequestLogMiddleware
from llm_gateway.providers import MockProvider, Provider

log = structlog.get_logger("llm_gateway.main")


async def _validation_error(_request: Request, exc: Exception) -> JSONResponse:
    # Fixed message: field names, values and locations are client-controlled, so none of
    # them are echoed. Clients can consult /openapi.json for the schema.
    assert isinstance(exc, RequestValidationError)
    return error_response(422, "validation_error", "Request validation failed.")


def new_worker_id() -> str:
    """host + process + boot id: shows which gateway process owns an in-flight reservation."""
    return f"{socket.gethostname()[:40]}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


async def drain_pending_writes(pending: set[asyncio.Task], timeout_seconds: float) -> None:
    """Wait (bounded) for ledger writes that outlive their requests. A write that does not
    finish leaves its row `reserved`: counted, never refunded; an operator resolves it."""
    if not pending:
        return
    _done, still_running = await asyncio.wait(set(pending), timeout=timeout_seconds)
    if still_running:
        log.error("shutdown_ledger_writes_unfinished", count=len(still_running))


def build_providers(settings: Settings) -> dict[str, Provider]:
    """The provider registry, keyed by the `provider:` value in models.yaml.

    Adding a provider (Azure OpenAI in R2) means one adapter module, one entry here and one
    new allowed `provider:` value in config.py. The API layer and generate.py do not change.
    """
    return {"mock": MockProvider(settings.mock_behavior)}


def create_app(settings: Settings, providers: Mapping[str, Provider] | None = None) -> FastAPI:
    """Build the app. Raises ConfigError (before serving anything) if configuration is invalid.

    `providers` replaces the registry; tests use it to inject a spy.
    """
    gateway_config: GatewayConfig = load_config(settings.config_dir)
    db = Database(settings)
    ledger = Ledger(db.pool)
    # Ledger writes that must outlive their request (an `unknown` write after a cancelled
    # provider call, a settle whose request was cancelled). Lives on app.state, not in a
    # module global, and is drained with a bounded wait before the pool closes.
    pending_writes: set[asyncio.Task] = set()
    generate_service = GenerateService(
        gateway_config,
        providers if providers is not None else build_providers(settings),
        settings.provider_timeout_seconds,
        ledger=ledger,
        worker_id=new_worker_id(),
        pending=pending_writes,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await db.open()
        try:
            yield
        finally:
            await drain_pending_writes(pending_writes, settings.shutdown_drain_seconds)
            await db.close()

    app = FastAPI(title="llm-gateway", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.gateway_config = gateway_config
    app.state.db = db
    app.state.authenticator = Authenticator(db.pool, gateway_config, settings.auth_concurrency)
    app.state.ledger = ledger
    app.state.pending_writes = pending_writes
    app.state.generate_service = generate_service
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_middleware(RequestLogMiddleware)
    app.include_router(health.router)
    app.include_router(v1.router)
    return app
