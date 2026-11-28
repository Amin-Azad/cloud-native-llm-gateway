"""Application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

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
from llm_gateway.log import RequestLogMiddleware
from llm_gateway.providers import MockProvider, Provider


async def _validation_error(_request: Request, exc: Exception) -> JSONResponse:
    # Fixed message: field names, values and locations are client-controlled, so none of
    # them are echoed. Clients can consult /openapi.json for the schema.
    assert isinstance(exc, RequestValidationError)
    return error_response(422, "validation_error", "Request validation failed.")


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
    generate_service = GenerateService(
        gateway_config,
        providers if providers is not None else build_providers(settings),
        settings.provider_timeout_seconds,
    )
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
    app.state.authenticator = Authenticator(db.pool, gateway_config, settings.auth_concurrency)
    app.state.generate_service = generate_service
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_middleware(RequestLogMiddleware)
    app.include_router(health.router)
    app.include_router(v1.router)
    return app
