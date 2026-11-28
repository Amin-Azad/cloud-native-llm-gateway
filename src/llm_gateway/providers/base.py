"""The provider interface (ADR 0001).

A provider adapter turns one `ProviderRequest` into one `ProviderResult` and classifies the
outcome itself, because only the adapter knows what the provider might have billed.
Providers know nothing about tenants, budgets, the ledger or the gateway's HTTP layer.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Literal, Protocol, get_args


class Outcome(enum.Enum):
    SUCCESS = "success"  # text and real token usage
    FAILED = "failed"  # the adapter can show the provider did NOT bill
    UNKNOWN = "unknown"  # anything ambiguous. When in doubt, an adapter returns this.


# The closed set of reason codes. Logs show a reason only if it is one of these, so an adapter
# cannot put free text (provider messages, prompt fragments) into the logs through `reason`.
# A new adapter adds its own codes here.
Reason = Literal[
    "mock_failed",
    "mock_unknown",
    "timeout",  # the adapter's own timeout fired
    "adapter_timeout",  # set by the orchestrator: the adapter overran timeout + grace
    "adapter_exception",  # set by the orchestrator: the adapter raised
    "adapter_invalid_result",  # set by the orchestrator: malformed ProviderResult
]
REASONS: frozenset[str] = frozenset(get_args(Reason))


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    model: str  # the provider's model name (in R1 the gateway alias is passed through)
    input: str
    max_output_tokens: int
    timeout_seconds: float


@dataclass(frozen=True, slots=True)
class ProviderResult:
    outcome: Outcome
    text: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    # One of REASONS, for logs only. Never provider text, never anything derived from the
    # prompt or the output. The orchestrator logs anything else as "unrecognized".
    reason: Reason | None = None


class Provider(Protocol):
    async def generate(self, request: ProviderRequest) -> ProviderResult:
        """Call the model once. Must not retry, and should not raise: classify instead."""
        ...
