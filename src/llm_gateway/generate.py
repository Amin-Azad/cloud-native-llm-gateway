"""Orchestration of one POST /v1/generate request.

This is the only module that will use both the ledger and the providers (ADR 0001). Today it
only calls the provider: no ledger, no idempotency, no clamping yet.

It returns a domain result and knows nothing about HTTP; the API layer maps outcomes to
status codes. Safety net around the adapter: an adapter that raises or hangs is treated as
`unknown`, never `failed`, because the call may have been sent and billed. Only `Exception`
is caught. `asyncio.CancelledError` (client disconnect, shutdown) is a BaseException and
propagates, so it is never turned into a response.

The provider is called at most once per request. There is no retry.
"""

from __future__ import annotations

import asyncio
import enum
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog

from llm_gateway.auth import Principal
from llm_gateway.config import ConfigError, GatewayConfig
from llm_gateway.providers import REASONS, Outcome, Provider, ProviderRequest, ProviderResult

log = structlog.get_logger("llm_gateway.generate")

DEFAULT_GRACE_SECONDS = 0.5


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0  # type() on purpose: bool is a subclass of int


def malformed_fields(result: object) -> list[str]:
    """Fixed names of the fields that make an adapter's result unusable (empty = well formed).

    Nothing from the adapter is read except through isinstance/type checks, and no value is
    ever returned, so the names are safe to log.
    """
    if not isinstance(result, ProviderResult):
        return ["result"]
    if not isinstance(result.outcome, Outcome):
        return ["outcome"]
    if result.outcome is not Outcome.SUCCESS:
        return []
    bad = []
    if not isinstance(result.text, str):
        bad.append("text")
    if not _is_count(result.input_tokens):
        bad.append("input_tokens")
    if not _is_count(result.output_tokens):
        bad.append("output_tokens")
    return bad


def loggable_reason(reason: object) -> str | None:
    """None stays None; a known code is logged as is; anything else is "unrecognized"."""
    if reason is None:
        return None
    return reason if isinstance(reason, str) and reason in REASONS else "unrecognized"


class GenerateOutcome(enum.Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # provider did not bill
    UNKNOWN = "unknown"  # may have been billed


@dataclass(frozen=True, slots=True)
class GenerateCommand:
    principal: Principal
    model: str  # an alias already checked against the tenant's allowlist
    input: str
    max_output_tokens: int


@dataclass(frozen=True, slots=True)
class GenerateResult:
    outcome: GenerateOutcome
    request_id: str
    model: str
    max_output_tokens: int
    created_at: datetime
    output: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class GenerateService:
    def __init__(
        self,
        config: GatewayConfig,
        providers: Mapping[str, Provider],
        timeout_seconds: float,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
    ) -> None:
        missing = sorted({m.provider for m in config.models.values()} - set(providers))
        if missing:  # fail at startup, not on the first request
            raise ConfigError([f"models.yaml: no provider adapter for {', '.join(missing)}"])
        self._config = config
        self._providers = providers
        self._timeout = timeout_seconds
        self._grace = grace_seconds

    async def run(self, command: GenerateCommand) -> GenerateResult:
        spec = self._config.models[command.model]
        request_id = str(uuid.uuid4())
        created_at = datetime.now(timezone.utc)
        provider_request = ProviderRequest(
            model=command.model,  # R2: spec.provider_model (the deployment name)
            input=command.input,
            max_output_tokens=command.max_output_tokens,
            timeout_seconds=self._timeout,
        )

        started = time.monotonic()
        result = await self._call(self._providers[spec.provider], provider_request)
        if result.outcome is Outcome.SUCCESS and self._usage_over_bound(
            request_id, command, result
        ):
            # Usage above the bound is not trustworthy. Unknown, not failed (it may have been
            # billed), no output returned, and no retry. The numeric evidence is in the
            # warning events above; how to account for it is designed with the ledger.
            result = ProviderResult(Outcome.UNKNOWN, reason="adapter_invalid_result")
        log.info(
            "provider_call",
            request_id=request_id,
            tenant_id=command.principal.tenant_id,
            app_id=command.principal.app_id,
            provider=spec.provider,
            model=command.model,
            outcome=result.outcome.value,
            reason=loggable_reason(result.reason),
            # Counts only if they are valid ones: a FAILED/UNKNOWN result is not validated
            # further, so its token fields could hold anything.
            input_tokens=result.input_tokens if _is_count(result.input_tokens) else None,
            output_tokens=result.output_tokens if _is_count(result.output_tokens) else None,
            duration_ms=round((time.monotonic() - started) * 1000),
        )

        base = {
            "request_id": request_id,
            "model": command.model,
            "max_output_tokens": command.max_output_tokens,
            "created_at": created_at,
        }
        if result.outcome is Outcome.SUCCESS:
            return GenerateResult(
                GenerateOutcome.SUCCEEDED,
                output=result.text,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                **base,
            )
        if result.outcome is Outcome.FAILED:
            return GenerateResult(GenerateOutcome.FAILED, **base)
        return GenerateResult(GenerateOutcome.UNKNOWN, **base)

    async def _call(self, provider: Provider, request: ProviderRequest) -> ProviderResult:
        try:
            result = await asyncio.wait_for(
                provider.generate(request), timeout=request.timeout_seconds + self._grace
            )
        except Exception as exc:  # NOT BaseException: CancelledError must propagate
            reason = "adapter_timeout" if isinstance(exc, TimeoutError) else "adapter_exception"
            # Exception type only: messages and tracebacks can carry request data.
            log.warning("provider_adapter_misbehaved", reason=reason, error_type=type(exc).__name__)
            return ProviderResult(Outcome.UNKNOWN, reason=reason)
        bad = malformed_fields(result)
        if bad:
            # Unknown, never failed (the call may have been billed) and never a success with
            # missing usage. Field names only: no value from the adapter is logged.
            log.warning("provider_result_invalid", fields=bad)
            return ProviderResult(Outcome.UNKNOWN, reason="adapter_invalid_result")
        return result

    @staticmethod
    def _usage_over_bound(
        request_id: str, command: GenerateCommand, result: ProviderResult
    ) -> bool:
        """True if well-formed usage exceeds a bound. Each breach is logged (counts only),
        so both can be reported for one request."""
        over = False
        if result.output_tokens > command.max_output_tokens:
            over = True
            log.warning(
                "provider_usage_over_cap",
                request_id=request_id,
                output_tokens=result.output_tokens,
                max_output_tokens=command.max_output_tokens,
            )
        input_bytes = len(command.input.encode("utf-8"))
        if result.input_tokens > input_bytes:  # the R1/mock bound; R2 revisits it per provider
            over = True
            log.warning(
                "provider_usage_over_bound",
                request_id=request_id,
                input_tokens=result.input_tokens,
                input_bytes=input_bytes,
            )
        return over
