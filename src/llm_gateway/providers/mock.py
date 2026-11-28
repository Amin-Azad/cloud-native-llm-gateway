"""Deterministic mock provider. Needs no network and no credentials.

Behaviour is chosen by configuration (`LLMGW_MOCK_BEHAVIOR`) or by a test constructing
`MockProvider(behavior=...)`. It NEVER reads the prompt to choose a behaviour.

Token accounting is defined so that it stays inside the upper bound the ledger reserves
(ADR 0002): input tokens = ceil(UTF-8 bytes / 4), which is never more than the byte length,
and output tokens <= `max_output_tokens`.
"""

from __future__ import annotations

import hashlib
from typing import Literal, get_args

from llm_gateway.providers.base import Outcome, ProviderRequest, ProviderResult

MockBehavior = Literal["success", "fail", "timeout", "unknown"]
MOCK_BEHAVIORS: tuple[str, ...] = get_args(MockBehavior)

_MAX_WORDS = 64


class MockProvider:
    def __init__(self, behavior: MockBehavior = "success") -> None:
        if behavior not in MOCK_BEHAVIORS:
            raise ValueError("unknown mock behavior")
        self._behavior = behavior

    async def generate(self, request: ProviderRequest) -> ProviderResult:
        # "timeout" returns at once instead of sleeping: deterministic and fast. It stands
        # for an adapter whose own timeout fired; the orchestrator's separate guard against
        # a hanging adapter is tested with its own fake.
        if self._behavior == "fail":
            return ProviderResult(Outcome.FAILED, reason="mock_failed")
        if self._behavior == "timeout":
            return ProviderResult(Outcome.UNKNOWN, reason="timeout")
        if self._behavior == "unknown":
            return ProviderResult(Outcome.UNKNOWN, reason="mock_unknown")

        data = request.input.encode("utf-8")
        digest = hashlib.sha256(data).digest()
        output_tokens = min(request.max_output_tokens, 1 + digest[0] % _MAX_WORDS)
        # One whitespace-separated word per output token, so the count can be checked.
        words = [
            "tok" + hashlib.sha256(digest + i.to_bytes(4, "big")).hexdigest()[:8]
            for i in range(output_tokens)
        ]
        return ProviderResult(
            Outcome.SUCCESS,
            text=" ".join(words),
            input_tokens=-(-len(data) // 4),
            output_tokens=output_tokens,
        )
