"""The provider interface (ADR 0001).

A provider adapter turns one `ProviderRequest` into one `ProviderResult` and classifies the
outcome itself, because only the adapter knows what the provider might have billed.
Providers know nothing about tenants, budgets, the ledger or the gateway's HTTP layer.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Protocol


class Outcome(enum.Enum):
    SUCCESS = "success"  # text and real token usage
    FAILED = "failed"  # the adapter can show the provider did NOT bill
    UNKNOWN = "unknown"  # anything ambiguous. When in doubt, an adapter returns this.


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
    # A fixed short code such as "timeout" or "connection_refused", for logs only. Never
    # provider text, never anything derived from the prompt or the output.
    reason: str | None = None


class Provider(Protocol):
    async def generate(self, request: ProviderRequest) -> ProviderResult:
        """Call the model once. Must not retry, and should not raise: classify instead."""
        ...
