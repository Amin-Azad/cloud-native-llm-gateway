"""`/v1` routes.

Order of checks for POST /v1/generate, fixed on purpose (ADR 0003):
    authenticate -> content type -> parse and validate body -> model allowlist -> provider
    (the provider is reached only through llm_gateway.generate, never imported here)
Authentication runs FIRST and the route takes the raw Request, because FastAPI would
otherwise decode the body before any dependency runs, and an unauthenticated caller with
malformed JSON would get a 422 instead of a 401. Every /v1 route must call `_authenticate`
first; tests/integration/test_auth_routes.py fails if a /v1 route answers a keyless request
with anything but the standard 401.

The raw body is read without a size cap after authentication. The 413 `input_too_large`
limit belongs to the prompt that adds it (ADR 0003).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from llm_gateway.api.errors import error_response
from llm_gateway.auth import AuthUnavailable, Principal, Unauthenticated
from llm_gateway.generate import GenerateCommand, GenerateOutcome

router = APIRouter(prefix="/v1", tags=["v1"])


class GenerateRequest(BaseModel):
    """Unknown fields are rejected (422), so a client-sent `tenant_id` is never ignored."""

    model_config = ConfigDict(extra="forbid", strict=True)

    # No pattern on purpose: any string that is not an allowed alias must give 403, not 422.
    model: Annotated[str, Field(min_length=1, max_length=200)]
    input: Annotated[str, Field(min_length=1)]
    # docs/api/v1.md: 1-32768, default 256. The default is part of v1 (it is part of the
    # idempotency identity), so it is filled in here, not downstream.
    max_output_tokens: Annotated[int, Field(ge=1, le=32768)] = 256


def unauthenticated_response() -> JSONResponse:
    """The one 401 for every credential failure: same status, headers and body."""
    return error_response(
        401, "unauthenticated", "Missing or invalid API key.", {"WWW-Authenticate": "Bearer"}
    )


async def _authenticate(request: Request) -> Principal | JSONResponse:
    try:
        return await request.app.state.authenticator.authenticate(
            request.headers.get("authorization")
        )
    except Unauthenticated:
        return unauthenticated_response()
    except AuthUnavailable:
        # Fail closed: if the key table cannot be read we cannot honestly say 401.
        return error_response(503, "ledger_unavailable", "The ledger is unavailable.")


def _is_json(request: Request) -> bool:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type == "application/json"


async def _parse_generate_body(request: Request) -> GenerateRequest:
    if not _is_json(request):
        raise RequestValidationError([])
    try:
        return GenerateRequest.model_validate_json(await request.body())
    except ValidationError:
        # Re-raised as the app's standard error so the fixed 422 body has one source.
        raise RequestValidationError([]) from None


@router.post(
    "/generate",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": GenerateRequest.model_json_schema()}},
        }
    },
)
async def generate(request: Request) -> JSONResponse:
    principal = await _authenticate(request)
    if isinstance(principal, JSONResponse):
        return principal

    body = await _parse_generate_body(request)

    tenant = request.app.state.gateway_config.tenants[principal.tenant_id]
    if body.model not in tenant.allowed_models:
        # Same response whether the model is unknown or merely not allowed for this tenant.
        return error_response(
            403, "model_not_allowed", "The model is unknown or not allowed for this tenant."
        )

    # Called only after every rejection above, so tests can prove the provider is not reached
    # on them. The service never sees HTTP; the status mapping lives here.
    result = await request.app.state.generate_service.run(
        GenerateCommand(
            principal=principal,
            model=body.model,
            input=body.input,
            max_output_tokens=body.max_output_tokens,
        )
    )
    if result.outcome is GenerateOutcome.FAILED:
        return error_response(502, "provider_error", "The model provider failed.")
    if result.outcome is GenerateOutcome.UNKNOWN:
        return error_response(
            504,
            "outcome_unknown",
            "The provider outcome is unknown and the request may have been billed. "
            "Do not retry blindly.",
        )
    has_usage = result.input_tokens is not None and result.output_tokens is not None
    # Only fields docs/api/v1.md defines. `cost` and `replayed` need the ledger
    # (see the interim note there).
    return JSONResponse(
        {
            "request_id": result.request_id,
            "model": result.model,
            "outcome": "succeeded",
            "output": result.output,
            "max_output_tokens": result.max_output_tokens,
            "usage": (
                {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens}
                if has_usage
                else None
            ),
            "created_at": result.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
    )
