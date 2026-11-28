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
from llm_gateway.providers import Outcome, Provider, ProviderRequest, ProviderResult

log = structlog.get_logger("llm_gateway.generate")

DEFAULT_GRACE_SECONDS = 0.5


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
        log.info(
            "provider_call",
            request_id=request_id,
            tenant_id=command.principal.tenant_id,
            app_id=command.principal.app_id,
            provider=spec.provider,
            model=command.model,
            outcome=result.outcome.value,
            reason=result.reason,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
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
        if not isinstance(result, ProviderResult) or (
            result.outcome is Outcome.SUCCESS and result.text is None
        ):
            return ProviderResult(Outcome.UNKNOWN, reason="adapter_invalid_result")
        return result
