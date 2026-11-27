"""Application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from llm_gateway import __version__
from llm_gateway.api import health
from llm_gateway.config import GatewayConfig, Settings, load_config
from llm_gateway.db import Database
from llm_gateway.log import RequestLogMiddleware


async def _validation_error(_request: Request, exc: Exception) -> JSONResponse:
    # Name the failing locations only; never echo the submitted input.
    assert isinstance(exc, RequestValidationError)
    locations = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
    return JSONResponse(
        {"error": {"code": "validation_error", "message": "Invalid request: " + ", ".join(locations)}},
        status_code=422,
    )


def create_app(settings: Settings) -> FastAPI:
    """Build the app. Raises ConfigError (before serving anything) if configuration is invalid."""
    gateway_config: GatewayConfig = load_config(settings.config_dir)
    db = Database(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await db.open()
        try:
            yield
        finally:
            await db.close()

    app = FastAPI(title="llm-gateway", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.gateway_config = gateway_config
    app.state.db = db
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_middleware(RequestLogMiddleware)
    app.include_router(health.router)
    return app
