"""GenerateService orchestration with fake providers (no database)."""

from __future__ import annotations

import asyncio
import time

import pytest

from llm_gateway.auth import Principal
from llm_gateway.config import ConfigError, load_config
from llm_gateway.generate import GenerateCommand, GenerateOutcome, GenerateService
from llm_gateway.providers import MockProvider, Outcome, ProviderRequest, ProviderResult

TIMEOUT = 0.05
GRACE = 0.05


class Scripted:
    """Counts calls; behaves as scripted. `action` is an async callable or a ProviderResult."""

    def __init__(self, action) -> None:
        self.action = action
        self.calls: list[ProviderRequest] = []

    async def generate(self, request):
        self.calls.append(request)
        if isinstance(self.action, ProviderResult):
            return self.action
        return await self.action(request)


def principal() -> Principal:
    return Principal(key_id="k" * 16, app_id="product-description-example", tenant_id="demo-retail")


def command(max_output_tokens: int = 77, text: str = "hello") -> GenerateCommand:
    return GenerateCommand(principal(), "mock-small", text, max_output_tokens)


@pytest.fixture
def config(repo_config_dir):
    return load_config(repo_config_dir)


def run(config, provider, cmd=None):
    service = GenerateService(config, {"mock": provider}, TIMEOUT, GRACE)
    return asyncio.run(service.run(cmd or command()))


def test_success_carries_output_and_usage(config):
    provider = Scripted(ProviderResult(Outcome.SUCCESS, "out words", 3, 2))
    result = run(config, provider)
    assert result.outcome is GenerateOutcome.SUCCEEDED
    assert (result.output, result.input_tokens, result.output_tokens) == ("out words", 3, 2)
    assert result.model == "mock-small" and result.max_output_tokens == 77
    assert len(provider.calls) == 1


def test_failed_is_failed_without_output(config):
    provider = Scripted(ProviderResult(Outcome.FAILED, reason="x"))
    result = run(config, provider)
    assert result.outcome is GenerateOutcome.FAILED and result.output is None
    assert len(provider.calls) == 1


def test_unknown_is_unknown_without_output(config):
    provider = Scripted(ProviderResult(Outcome.UNKNOWN, reason="timeout"))
    result = run(config, provider)
    assert result.outcome is GenerateOutcome.UNKNOWN and result.output is None
    assert len(provider.calls) == 1


def test_the_provider_gets_the_model_input_cap_and_timeout_unchanged(config):
    provider = Scripted(ProviderResult(Outcome.SUCCESS, "t", 1, 1))
    run(config, provider, command(max_output_tokens=77, text="the prompt"))
    assert provider.calls == [ProviderRequest("mock-small", "the prompt", 77, TIMEOUT)]


def test_an_adapter_that_raises_is_unknown_not_failed_and_is_not_retried(config):
    async def boom(_request):
        raise RuntimeError("secret detail that must not matter")

    provider = Scripted(boom)
    result = run(config, provider)
    assert result.outcome is GenerateOutcome.UNKNOWN
    assert len(provider.calls) == 1


def test_an_adapter_that_hangs_is_cut_off_quickly_as_unknown(config):
    async def hang(_request):
        await asyncio.sleep(30)

    provider = Scripted(hang)
    started = time.monotonic()
    result = run(config, provider)
    assert time.monotonic() - started < 0.5  # timeout 0.05 + grace 0.05, well under 1s
    assert result.outcome is GenerateOutcome.UNKNOWN
    assert len(provider.calls) == 1


def test_an_invalid_adapter_result_is_unknown(config):
    result = run(config, Scripted(ProviderResult(Outcome.SUCCESS, text=None)))
    assert result.outcome is GenerateOutcome.UNKNOWN

    async def returns_none(_request):
        return None

    result = run(config, Scripted(returns_none))
    assert result.outcome is GenerateOutcome.UNKNOWN


def test_cancellation_propagates_and_is_not_turned_into_a_response(config):
    started = asyncio.Event()

    async def wait_forever(_request):
        started.set()
        await asyncio.sleep(30)

    provider = Scripted(wait_forever)
    service = GenerateService(config, {"mock": provider}, timeout_seconds=30, grace_seconds=30)

    async def scenario():
        task = asyncio.create_task(service.run(command()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()

    asyncio.run(scenario())
    assert len(provider.calls) == 1


def test_an_adapter_that_raises_cancellation_itself_also_propagates(config):
    async def cancelled(_request):
        raise asyncio.CancelledError

    service = GenerateService(config, {"mock": Scripted(cancelled)}, TIMEOUT, GRACE)

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await service.run(command())

    asyncio.run(scenario())


def test_a_model_whose_provider_has_no_adapter_fails_at_startup(config):
    with pytest.raises(ConfigError):
        GenerateService(config, {}, TIMEOUT)


def test_the_real_mock_provider_works_end_to_end(config):
    result = run(config, MockProvider())
    assert result.outcome is GenerateOutcome.SUCCEEDED
    assert result.output_tokens <= 77
