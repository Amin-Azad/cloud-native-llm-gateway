"""`/v1` routes.

Order of checks for POST /v1/generate, fixed on purpose (ADR 0003):
    authenticate -> content type -> Idempotency-Key header (422) -> capped body read (413)
    -> parse and validate body (422) -> model allowlist (403) -> input byte limit (413)
    -> llm_gateway.generate (where an existing key is answered before any budget, pricing or
    config rejection; ADR 0002)
    (the provider is reached only through llm_gateway.generate, never imported here)
Authentication runs FIRST and the route takes the raw Request, because FastAPI would
otherwise decode the body before any dependency runs, and an unauthenticated caller with
malformed JSON would get a 422 instead of a 401. Every /v1 route must call `_authenticate`
first; tests/integration/test_auth_routes.py fails if a /v1 route answers a keyless request
with anything but the standard 401.

The body is read only after authentication, in chunks, and abandoned as soon as it exceeds a
cap derived from the tenant's input limit (so a missing or false Content-Length cannot make the
gateway buffer an unbounded body). The tenant always comes from the key.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from llm_gateway.api.errors import error_response
from llm_gateway.auth import AuthUnavailable, Principal, Unauthenticated
from llm_gateway.generate import GenerateCommand, GenerateOutcome, GenerateResult
from llm_gateway.idempotency import InvalidIdempotencyKey, parse_idempotency_key
from llm_gateway.ledger import (
    BudgetConfigMismatch,
    BudgetExceeded,
    IdempotencyKeyReused,
    LedgerUnavailable,
)

router = APIRouter(prefix="/v1", tags=["v1"])

# JSON escaping can turn one input byte into at most 6 body bytes (\u00XX for a control
# character), so a body larger than 6 x the byte limit plus room for the other fields cannot
# carry an input within the limit. The exact limit is checked on the decoded input afterwards.
_JSON_ESCAPE_FACTOR = 6
_BODY_OVERHEAD_BYTES = 16 * 1024
_PERIOD = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])", re.ASCII)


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
        return ledger_unavailable_response()


def ledger_unavailable_response() -> JSONResponse:
    return error_response(503, "ledger_unavailable", "The ledger is unavailable.")


def _input_too_large() -> JSONResponse:
    return error_response(413, "input_too_large", "The input exceeds this tenant's size limit.")


def _is_json(request: Request) -> bool:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type == "application/json"


def body_cap(max_input_bytes: int) -> int:
    return _JSON_ESCAPE_FACTOR * max_input_bytes + _BODY_OVERHEAD_BYTES


async def read_capped(request: Request, cap: int) -> bytes | None:
    """The request body, or None as soon as it is known to exceed `cap` bytes.

    A Content-Length above the cap is refused without reading anything. It is only a hint:
    the chunks actually received are counted, so a chunked body, a missing header or a lying
    one is cut off at the cap too, without buffering the rest.
    """
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > cap:
        return None
    received = bytearray()
    async for chunk in request.stream():
        received += chunk
        if len(received) > cap:
            return None
    return bytes(received)


def _parse_generate_body(raw: bytes) -> GenerateRequest:
    try:
        return GenerateRequest.model_validate_json(raw)
    except ValidationError:
        # Re-raised as the app's standard error so the fixed 422 body has one source.
        raise RequestValidationError([]) from None


def _generate_body(result: GenerateResult) -> dict[str, object]:
    has_usage = result.input_tokens is not None and result.output_tokens is not None
    cost = result.cost
    return {
        "request_id": result.request_id,
        "model": result.model,
        "outcome": result.outcome.value,
        "output": result.output,
        "max_output_tokens": result.max_output_tokens,
        "usage": (
            {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens}
            if has_usage
            else None
        ),
        "cost": {
            "state": cost.state,
            "estimated_micro_usd": cost.estimated_micro_usd,
            "settled_micro_usd": cost.settled_micro_usd,
            "uncertain_micro_usd": cost.uncertain_micro_usd,
            "pricing_version": cost.pricing_version,
            "budget_period": cost.budget_period,
        },
        "replayed": result.replayed,
        "created_at": result.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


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

    tenant = request.app.state.gateway_config.tenants[principal.tenant_id]
    if not _is_json(request):
        raise RequestValidationError([])
    try:  # before the body is read; the value is never echoed or logged
        idempotency_key = parse_idempotency_key(request.headers.getlist("idempotency-key"))
    except InvalidIdempotencyKey:
        raise RequestValidationError([]) from None
    raw = await read_capped(request, body_cap(tenant.max_input_bytes))
    if raw is None:
        return _input_too_large()
    body = _parse_generate_body(raw)

    if body.model not in tenant.allowed_models:
        # Same response whether the model is unknown or merely not allowed for this tenant.
        return error_response(
            403, "model_not_allowed", "The model is unknown or not allowed for this tenant."
        )
    try:
        input_bytes = len(body.input.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate that slipped past JSON parsing
        raise RequestValidationError([]) from None
    if input_bytes > tenant.max_input_bytes:  # UTF-8 bytes, not characters; before any reserve
        return _input_too_large()

    # Called only after every rejection above, so tests can prove the provider is not reached
    # on them. The service never sees HTTP; the status mapping lives here.
    try:
        result = await request.app.state.generate_service.run(
            GenerateCommand(
                principal=principal,
                model=body.model,
                input=body.input,
                max_output_tokens=body.max_output_tokens,
                idempotency_key=idempotency_key,
            )
        )
    except IdempotencyKeyReused:
        # No ledger fields: nothing of the other request is revealed beyond the conflict.
        return error_response(
            409,
            "idempotency_key_reused",
            "This Idempotency-Key was used with a different request.",
        )
    except BudgetExceeded:
        return error_response(
            402, "budget_exceeded", "The request does not fit the remaining budget."
        )
    except BudgetConfigMismatch:
        return error_response(
            503, "budget_config_mismatch", "The budget configuration is inconsistent."
        )
    except LedgerUnavailable:
        return ledger_unavailable_response()

    fields = _generate_body(result)
    if result.outcome is GenerateOutcome.IN_PROGRESS:
        return error_response(
            409,
            "request_in_progress",
            "The original request with this Idempotency-Key has not finished. "
            "Retry later with the same key.",
            extra=fields,
        )
    if result.outcome is GenerateOutcome.FAILED:
        return error_response(
            502, "provider_error", "The model provider failed.", extra=fields
        )
    if result.outcome is GenerateOutcome.UNKNOWN:
        return error_response(
            504,
            "outcome_unknown",
            "The provider outcome is unknown and the request may have been billed. "
            "Do not retry blindly.",
            extra=fields,
        )
    return JSONResponse(fields)


def _parse_period(value: str | None) -> date | None:
    if value is None:
        return None
    if _PERIOD.fullmatch(value) is None:
        raise RequestValidationError([])
    try:
        return date(int(value[:4]), int(value[5:]), 1)
    except ValueError:  # year 0000
        raise RequestValidationError([]) from None


@router.get("/usage")
async def usage(request: Request) -> JSONResponse:
    principal = await _authenticate(request)  # first, always (the route sweep enforces it)
    if isinstance(principal, JSONResponse):
        return principal
    period = _parse_period(request.query_params.get("period"))
    try:
        # The tenant comes from the key. Nothing in the request can select another one.
        report = await request.app.state.ledger.usage(principal.tenant_id, period)
    except LedgerUnavailable:
        return ledger_unavailable_response()
    return JSONResponse(
        {
            "tenant_id": report.tenant_id,
            "period": f"{report.period:%Y-%m}",
            "budget_limit_micro_usd": report.budget_limit_micro_usd,
            "reserved_micro_usd": report.reserved_micro_usd,
            "settled_micro_usd": report.settled_micro_usd,
            "uncertain_micro_usd": report.uncertain_micro_usd,
            "available_micro_usd": report.available_micro_usd,
            "requests": report.requests,
        }
    )
