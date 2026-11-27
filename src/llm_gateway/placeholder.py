"""TEMPORARY stand-in for the generate flow. Remove when the provider interface and ledger land
(prompts 1.4/1.5). This is NOT a provider interface and does not call anything.

It exists so POST /v1/generate can be built and tested up to the authorization step. It is
stored on `app.state.generate_handler`, so tests replace it with a spy to prove it is not
reached when a request is rejected.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from llm_gateway.auth import Principal

if TYPE_CHECKING:
    from llm_gateway.api.v1 import GenerateRequest


async def generate_placeholder(principal: Principal, request: GenerateRequest) -> dict[str, Any]:
    # Echoes only what the gateway derived, never the prompt text.
    return {
        "placeholder": True,
        "tenant_id": principal.tenant_id,
        "app_id": principal.app_id,
        "model": request.model,
    }
