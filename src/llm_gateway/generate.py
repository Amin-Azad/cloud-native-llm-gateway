"""Orchestration of one POST /v1/generate request: reserve -> call -> settle (ADR 0002).

This is the only module that uses both the ledger and the providers (ADR 0001). It returns a
domain result and knows nothing about HTTP; the API layer maps outcomes to status codes.

Flow, with no database transaction or pooled connection held during the provider call:
    clamp the output cap -> estimate -> ledger.reserve (committed) -> provider (once, no retry)
    -> ledger.settle / release / mark_unknown (a new transaction).
Ledger errors raised by `reserve` (BudgetExceeded, BudgetConfigMismatch, LedgerUnavailable,
IdempotencyKeyReused) propagate: in every one of those cases the provider was not called. An
IdempotentReplay (the key already exists with the same payload) is answered from the stored
row, also without a provider call.

Safety net around the adapter: an adapter that raises or hangs is treated as `unknown`, never
`failed`, because the call may have been sent and billed. Only `Exception` is caught there.

Cancellation (client disconnect, shutdown): `asyncio.CancelledError` is never swallowed. If it
arrives while the provider call is in flight, the reservation is moved to `unknown` first, by
a separate task that is shielded from the cancellation and tracked in `pending` so shutdown
can drain it; then the cancellation continues. If it arrives while settling, the settlement
(whose outcome is known) is shielded and completes. If the write itself cannot complete, the
row stays `reserved`: counted, never refunded.
"""

from __future__ import annotations

import asyncio
import enum
import time
import uuid
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from datetime import datetime

import structlog

from llm_gateway.auth import Principal
from llm_gateway.config import ConfigError, GatewayConfig, ModelSpec, TenantSpec
from llm_gateway.idempotency import payload_hash
from llm_gateway.ledger import (
    Breach,
    IdempotentReplay,
    Ledger,
    ReportedUsage,
    Reservation,
    ReserveCommand,
    Settlement,
    StoredRequest,
    estimate_micro_usd,
)
from llm_gateway.providers import (
    NON_BILLABLE_REASONS,
    REASONS,
    Outcome,
    Provider,
    ProviderRequest,
    ProviderResult,
)

log = structlog.get_logger("llm_gateway.generate")

DEFAULT_GRACE_SECONDS = 0.5
# Upper bound on how long a cancelled request waits for its `unknown` write before letting
# the cancellation continue. The write itself keeps running in its own task.
CANCEL_WRITE_TIMEOUT_SECONDS = 5.0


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
    if result.outcome is Outcome.FAILED:
        # A refund needs positive evidence: only a reason the contract lists as definitively
        # non-billable may release. Anything else (none, "timeout", an unrecognized or
        # unhashable value) is ambiguous and the caller turns it into `unknown`. isinstance
        # first: an adapter-supplied list or dict would make the set lookup raise.
        recognized = isinstance(result.reason, str) and result.reason in NON_BILLABLE_REASONS
        return [] if recognized else ["reason"]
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
    IN_PROGRESS = "in_progress"  # only on a replay of a request that has not finished


@dataclass(frozen=True, slots=True)
class GenerateCommand:
    principal: Principal
    model: str  # an alias already checked against the tenant's allowlist
    input: str
    max_output_tokens: int  # as requested; the effective cap is computed here
    idempotency_key: str | None = None  # already validated by the API layer


@dataclass(frozen=True, slots=True)
class CostInfo:
    """`state` is a ledger state or the API-only `unconfirmed`. Amounts are None only when
    unconfirmed (the final write could not be confirmed)."""

    state: str
    estimated_micro_usd: int
    settled_micro_usd: int | None
    uncertain_micro_usd: int | None
    pricing_version: str
    budget_period: str  # YYYY-MM


@dataclass(frozen=True, slots=True)
class GenerateResult:
    outcome: GenerateOutcome
    request_id: str
    model: str
    max_output_tokens: int  # the effective cap
    created_at: datetime
    cost: CostInfo
    output: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    replayed: bool = False  # True: the stored record of an earlier request with the same key


_REPLAY_OUTCOME = {
    "settled": GenerateOutcome.SUCCEEDED,
    "released": GenerateOutcome.FAILED,
    "unknown": GenerateOutcome.UNKNOWN,
    "reserved": GenerateOutcome.IN_PROGRESS,
}


class GenerateService:
    def __init__(
        self,
        config: GatewayConfig,
        providers: Mapping[str, Provider],
        timeout_seconds: float,
        *,
        ledger: Ledger,
        worker_id: str,
        pending: set[asyncio.Task],
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
    ) -> None:
        missing = sorted({m.provider for m in config.models.values()} - set(providers))
        if missing:  # fail at startup, not on the first request
            raise ConfigError([f"models.yaml: no provider adapter for {', '.join(missing)}"])
        self._config = config
        self._providers = providers
        self._timeout = timeout_seconds
        self._grace = grace_seconds
        self._ledger = ledger
        self._worker_id = worker_id
        self._pending = pending  # ledger writes that must outlive their request (app.state)

    async def run(self, command: GenerateCommand) -> GenerateResult:
        spec = self._config.models[command.model]
        tenant = self._config.tenants[command.principal.tenant_id]
        # Effective cap (docs/api/v1.md): never more than the tenant or the model allows.
        cap = min(command.max_output_tokens, tenant.max_output_tokens, spec.max_output_tokens)
        input_bytes = len(command.input.encode("utf-8"))
        request_id = str(uuid.uuid4())

        key = command.idempotency_key
        # Raises BudgetExceeded / BudgetConfigMismatch / LedgerUnavailable / IdempotencyKeyReused,
        # or IdempotentReplay (answered from the stored row below: never a provider call).
        # Returns only after the reservation is COMMITTED. Until then the provider is not
        # reachable from here.
        try:
            reservation = await self._reserve(
                command, spec, tenant, cap, input_bytes, request_id, key
            )
        except IdempotentReplay as dup:
            return self._replay_result(dup.record)
        return await self._call_and_settle(command, spec, reservation, cap, request_id)

    async def _reserve(
        self,
        command: GenerateCommand,
        spec: ModelSpec,
        tenant: TenantSpec,
        cap: int,
        input_bytes: int,
        request_id: str,
        key: str | None,
    ) -> Reservation:
        return await self._ledger.reserve(
            ReserveCommand(
                request_id=request_id,
                tenant_id=command.principal.tenant_id,
                app_id=command.principal.app_id,
                key_id=command.principal.key_id,
                model=command.model,
                provider=spec.provider,
                pricing_version=self._config.pricing_version,
                input_price_micro_usd_per_1k=spec.input_micro_usd_per_1k_tokens,
                output_price_micro_usd_per_1k=spec.output_micro_usd_per_1k_tokens,
                max_output_tokens=cap,
                input_bytes=input_bytes,
                estimated_micro_usd=estimate_micro_usd(
                    input_bytes,
                    cap,
                    spec.input_micro_usd_per_1k_tokens,
                    spec.output_micro_usd_per_1k_tokens,
                ),
                budget_limit_micro_usd=tenant.monthly_budget_micro_usd,
                worker_id=self._worker_id,
                idempotency_key=key,
                # Identity = what the client asked for (default applied), not the effective cap.
                payload_hash=(
                    None
                    if key is None
                    else payload_hash(command.model, command.input, command.max_output_tokens)
                ),
            )
        )

    @staticmethod
    def _replay_result(record: StoredRequest) -> GenerateResult:
        """The stored record of an earlier request with the same key and payload. No output
        and no usage are stored, so none are returned; amounts come from the row."""
        log.info("replay_served", request_id=record.request_id, state=record.state)
        return GenerateResult(
            _REPLAY_OUTCOME[record.state],
            request_id=record.request_id,
            model=record.model,
            max_output_tokens=record.max_output_tokens,
            created_at=record.created_at,
            cost=CostInfo(
                record.state,
                record.estimated_micro_usd,
                record.settled_micro_usd or 0,
                record.uncertain_micro_usd or 0,
                record.pricing_version,
                f"{record.budget_period:%Y-%m}",
            ),
            replayed=True,
        )

    async def _call_and_settle(
        self,
        command: GenerateCommand,
        spec: ModelSpec,
        reservation: Reservation,
        cap: int,
        request_id: str,
    ) -> GenerateResult:
        provider_request = ProviderRequest(
            model=command.model,  # R2: spec.provider_model (the deployment name)
            input=command.input,
            max_output_tokens=cap,
            timeout_seconds=self._timeout,
        )
        started = time.monotonic()
        try:
            result = await self._call(self._providers[spec.provider], provider_request)
        except asyncio.CancelledError:
            # The provider may already have billed: record `unknown` (never refund), then let
            # the cancellation continue.
            await self._write_unknown_on_cancel(reservation)
            raise

        breach = (
            self._usage_breach(request_id, cap, command, result)
            if result.outcome is Outcome.SUCCESS
            else None
        )
        if breach is not None:
            # Usage above the bound is not trusted: unknown (it may have been billed), no
            # output, no retry. The reported counts go on the ledger row.
            reported = ReportedUsage(result.input_tokens, result.output_tokens, breach)
            result = ProviderResult(Outcome.UNKNOWN, reason="adapter_invalid_result")
        else:
            reported = None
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

        error_code = loggable_reason(result.reason)
        if result.outcome is Outcome.SUCCESS:
            outcome = GenerateOutcome.SUCCEEDED
            settle: Awaitable[Settlement] = self._ledger.settle(
                reservation, result.input_tokens, result.output_tokens
            )
        elif result.outcome is Outcome.FAILED:
            outcome = GenerateOutcome.FAILED
            settle = self._ledger.release(reservation, error_code)  # definitively non-billable
        else:
            outcome = GenerateOutcome.UNKNOWN
            settle = self._ledger.mark_unknown(reservation, error_code, reported)
        settlement = await self._shielded(settle)

        succeeded = outcome is GenerateOutcome.SUCCEEDED
        if succeeded and settlement.confirmed and settlement.state != "settled":
            # The ledger kept this "success" as something other than settled (e.g. its cost
            # exceeded the reservation, so it is `unknown`). Treat it like any other over-bound
            # result: unknown, no output, no usage. An UNCONFIRMED settlement is untouched by
            # this: the provider did succeed, so the response still carries the output.
            outcome, succeeded = GenerateOutcome.UNKNOWN, False
        return GenerateResult(
            outcome,
            request_id=request_id,
            model=command.model,
            max_output_tokens=cap,
            created_at=reservation.created_at,
            cost=self._cost(settlement, reservation),
            output=result.text if succeeded else None,
            input_tokens=result.input_tokens if succeeded else None,
            output_tokens=result.output_tokens if succeeded else None,
        )

    # ------------------------------------------------------------------ ledger writes

    def _cost(self, settlement: Settlement, reservation: Reservation) -> CostInfo:
        period = f"{settlement.budget_period:%Y-%m}"
        estimated = reservation.estimated_micro_usd
        # The version comes from the stored row (via the settlement), never from the current
        # configuration: a reload between reserve and settle must not relabel the cost.
        version = settlement.pricing_version
        if not settlement.confirmed:
            return CostInfo("unconfirmed", estimated, None, None, version, period)
        return CostInfo(
            settlement.state,
            estimated,
            settlement.settled_micro_usd or 0,
            settlement.uncertain_micro_usd or 0,
            version,
            period,
        )

    async def _shielded(self, work: Awaitable[Settlement]) -> Settlement:
        """Run a ledger write in its own task. If the request is cancelled while waiting, the
        task keeps running (it is tracked in `pending`, which shutdown drains)."""
        task = asyncio.ensure_future(work)
        self._pending.add(task)
        task.add_done_callback(self._write_done)
        return await asyncio.shield(task)

    def _write_done(self, task: asyncio.Task) -> None:
        self._pending.discard(task)
        if not task.cancelled() and task.exception() is not None:  # also marks it retrieved
            log.error("ledger_write_failed", error_type=type(task.exception()).__name__)

    async def _write_unknown_on_cancel(self, reservation: Reservation) -> None:
        try:
            async with asyncio.timeout(CANCEL_WRITE_TIMEOUT_SECONDS):
                await self._shielded(self._ledger.mark_unknown(reservation, "cancelled"))
        except Exception as exc:  # noqa: BLE001 - the row then stays `reserved`: counted, safe
            log.warning("cancel_write_incomplete", error_type=type(exc).__name__)

    # ------------------------------------------------------------------ provider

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
    def _usage_breach(
        request_id: str, cap: int, command: GenerateCommand, result: ProviderResult
    ) -> Breach | None:
        """Which bound a well-formed result's usage exceeds (None = within both). Each breach
        is logged (counts only), so both are reported for one request."""
        over_cap = result.output_tokens > cap
        if over_cap:
            log.warning(
                "provider_usage_over_cap",
                request_id=request_id,
                output_tokens=result.output_tokens,
                max_output_tokens=cap,
            )
        input_bytes = len(command.input.encode("utf-8"))
        over_input = result.input_tokens > input_bytes  # the R1/mock bound; R2 revisits it
        if over_input:
            log.warning(
                "provider_usage_over_bound",
                request_id=request_id,
                input_tokens=result.input_tokens,
                input_bytes=input_bytes,
            )
        if over_cap and over_input:
            return "both"
        return "output_cap" if over_cap else "input_bound" if over_input else None
