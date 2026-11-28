"""GenerateService orchestration with fake providers (no database)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from llm_gateway.auth import Principal
from llm_gateway.config import ConfigError, load_config
from llm_gateway.generate import GenerateCommand, GenerateOutcome, GenerateService
from llm_gateway.providers import (
    NON_BILLABLE_REASONS,
    REASONS,
    MockProvider,
    Outcome,
    ProviderRequest,
    ProviderResult,
)
from tests.unit.fake_ledger import FakeLedger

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


def make_service(config, provider, ledger=None, timeout=TIMEOUT, grace=GRACE):
    return GenerateService(
        config,
        {"mock": provider},
        timeout,
        ledger=ledger if ledger is not None else FakeLedger(),
        worker_id="test-worker",
        pending=set(),
        grace_seconds=grace,
    )


def run(config, provider, cmd=None, ledger=None):
    return asyncio.run(make_service(config, provider, ledger).run(cmd or command()))


def test_success_carries_output_and_usage(config):
    provider = Scripted(ProviderResult(Outcome.SUCCESS, "out words", 3, 2))
    result = run(config, provider)
    assert result.outcome is GenerateOutcome.SUCCEEDED
    assert (result.output, result.input_tokens, result.output_tokens) == ("out words", 3, 2)
    assert result.model == "mock-small" and result.max_output_tokens == 77
    assert len(provider.calls) == 1


def test_failed_is_failed_without_output(config):
    provider = Scripted(ProviderResult(Outcome.FAILED, reason="mock_failed"))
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
    service = make_service(config, provider, timeout=30, grace=30)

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

    service = make_service(config, Scripted(cancelled))

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await service.run(command())

    asyncio.run(scenario())


def test_a_model_whose_provider_has_no_adapter_fails_at_startup(config):
    with pytest.raises(ConfigError):
        GenerateService(
            config, {}, TIMEOUT, ledger=FakeLedger(), worker_id="w", pending=set()
        )


# --------------------------------------------------------------------------- malformed results

SECRET = "SECRET-MARKER-5e1 <prompt>"
FIELD_NAMES = {"result", "outcome", "text", "input_tokens", "output_tokens", "reason"}


class Returns:
    """Returns exactly `value` (any object, even a malformed one); counts calls."""

    def __init__(self, value) -> None:
        self.value = value
        self.calls: list[ProviderRequest] = []

    async def generate(self, request):
        self.calls.append(request)
        return self.value


def events(log_stream) -> list[dict]:
    """The gateway's own log events (DEBUG logging also carries asyncio's chatter)."""
    lines = [json.loads(line) for line in log_stream.getvalue().splitlines() if line.strip()]
    return [e for e in lines if str(e.get("logger", "")).startswith("llm_gateway")]


def named(log_stream, event: str) -> list[dict]:
    return [e for e in events(log_stream) if e["event"] == event]


def ok(**changes) -> ProviderResult:
    base = dict(outcome=Outcome.SUCCESS, text=SECRET, input_tokens=3, output_tokens=2)
    return ProviderResult(**{**base, **changes})


MALFORMED = {
    "text missing": ok(text=None),
    "text is an int": ok(text=123),
    "text is bytes": ok(text=SECRET.encode()),
    "text is a list": ok(text=[SECRET]),
    **{
        f"{field} = {bad!r}": ok(**{field: bad})
        for field in ("input_tokens", "output_tokens")
        for bad in (-1, True, False, 1.5, "3", SECRET, None)
    },
    "outcome is a string": ok(outcome="success"),
    "outcome is None": ok(outcome=None),
    "outcome is an int": ok(outcome=1),
    "outcome is a secret string": ok(outcome=SECRET),
    "result is None": None,
    "result is a dict": {"outcome": SECRET, "text": SECRET},
    "result is a string": SECRET,
}


@pytest.mark.parametrize("result", list(MALFORMED.values()), ids=list(MALFORMED))
def test_a_malformed_result_is_unknown_never_failed_or_succeeded(config, log_stream, result):
    provider = Returns(result)
    outcome = run(config, provider)
    assert outcome.outcome is GenerateOutcome.UNKNOWN
    assert (outcome.output, outcome.input_tokens, outcome.output_tokens) == (None, None, None)
    assert len(provider.calls) == 1  # no retry
    (invalid,) = named(log_stream, "provider_result_invalid")
    assert invalid["fields"] and set(invalid["fields"]) <= FIELD_NAMES
    (call,) = named(log_stream, "provider_call")
    assert (call["outcome"], call["reason"]) == ("unknown", "adapter_invalid_result")
    assert SECRET not in log_stream.getvalue() and "SECRET-MARKER" not in log_stream.getvalue()


def test_a_failed_or_unknown_result_needs_no_text_or_usage(config, log_stream):
    # A FAILED result is only accepted with a recognized non-billable reason; it needs nothing
    # else. An UNKNOWN result needs no reason at all.
    for outcome, reason in ((Outcome.FAILED, "mock_failed"), (Outcome.UNKNOWN, None)):
        provider = Returns(ProviderResult(outcome, reason=reason))
        result = run(config, provider)
        assert result.outcome is not GenerateOutcome.SUCCEEDED
        assert len(provider.calls) == 1
    assert named(log_stream, "provider_result_invalid") == []


@pytest.mark.parametrize("outcome", [Outcome.FAILED, Outcome.UNKNOWN])
def test_junk_in_a_non_success_results_fields_never_reaches_the_logs(config, log_stream, outcome):
    junk = ProviderResult(outcome, SECRET, SECRET, [SECRET], "mock_failed")  # type: ignore[arg-type]
    provider = Returns(junk)
    result = run(config, provider)
    assert result.output is None and len(provider.calls) == 1
    (call,) = named(log_stream, "provider_call")
    assert (call["input_tokens"], call["output_tokens"]) == (None, None)
    assert "SECRET-MARKER" not in log_stream.getvalue()


def test_the_invalid_field_names_are_the_ones_that_failed(config, log_stream):
    run(config, Returns(ok(text=None, input_tokens=True, output_tokens=-1)))
    (invalid,) = named(log_stream, "provider_result_invalid")
    assert invalid["fields"] == ["text", "input_tokens", "output_tokens"]


def test_sensitive_content_in_every_invalid_field_never_reaches_the_logs(config, log_stream):
    run(config, Returns(ProviderResult(SECRET, SECRET, SECRET, SECRET, SECRET)))  # type: ignore[arg-type]
    run(config, Returns({"text": SECRET}))
    assert "SECRET-MARKER" not in log_stream.getvalue()


# --------------------------------------------------------------------------- usage bounds


def assert_unknown_after_one_call(result, provider, log_stream) -> None:
    """Over-bound usage: UNKNOWN (not failed, not succeeded), nothing returned to the caller,
    one provider call (no retry), and no adapter text in the logs."""
    assert result.outcome is GenerateOutcome.UNKNOWN
    assert (result.output, result.input_tokens, result.output_tokens) == (None, None, None)
    assert len(provider.calls) == 1
    (call,) = named(log_stream, "provider_call")
    assert (call["outcome"], call["reason"]) == ("unknown", "adapter_invalid_result")
    assert "SECRET-MARKER" not in log_stream.getvalue()


def test_output_tokens_over_the_cap_are_unknown_with_evidence_logged(config, log_stream):
    provider = Returns(ok(input_tokens=3, output_tokens=78))  # cap is 77
    result = run(config, provider)
    assert_unknown_after_one_call(result, provider, log_stream)
    (event,) = named(log_stream, "provider_usage_over_cap")
    assert (event["output_tokens"], event["max_output_tokens"]) == (78, 77)
    assert named(log_stream, "provider_usage_over_bound") == []


def test_input_tokens_over_the_utf8_byte_length_are_unknown_with_evidence_logged(
    config, log_stream
):
    provider = Returns(ok(input_tokens=6, output_tokens=1))  # "hello" is 5 bytes
    result = run(config, provider, command(text="hello"))
    assert_unknown_after_one_call(result, provider, log_stream)
    (event,) = named(log_stream, "provider_usage_over_bound")
    assert (event["input_tokens"], event["input_bytes"]) == (6, 5)
    assert named(log_stream, "provider_usage_over_cap") == []


def test_the_bound_is_bytes_not_characters(config, log_stream):
    # "é" is 1 character but 2 UTF-8 bytes: 2 tokens is at the bound, 3 is over it.
    at_bound, over = Returns(ok(input_tokens=2, output_tokens=1)), Returns(
        ok(input_tokens=3, output_tokens=1)
    )
    assert run(config, at_bound, command(text="é")).outcome is GenerateOutcome.SUCCEEDED
    assert named(log_stream, "provider_usage_over_bound") == []
    assert run(config, over, command(text="é")).outcome is GenerateOutcome.UNKNOWN
    assert len(named(log_stream, "provider_usage_over_bound")) == 1
    assert len(at_bound.calls) == len(over.calls) == 1


def test_both_bounds_exceeded_is_unknown_with_both_events_logged(config, log_stream):
    provider = Returns(ok(input_tokens=99, output_tokens=99))
    result = run(config, provider, command(text="hi"))
    assert_unknown_after_one_call(result, provider, log_stream)
    assert len(named(log_stream, "provider_usage_over_cap")) == 1
    assert len(named(log_stream, "provider_usage_over_bound")) == 1


def test_usage_exactly_at_the_bounds_is_succeeded_and_logs_no_event(config, log_stream):
    provider = Returns(ok(input_tokens=5, output_tokens=77))  # 5 bytes, cap 77
    result = run(config, provider, command(max_output_tokens=77, text="hello"))
    assert result.outcome is GenerateOutcome.SUCCEEDED
    assert (result.output, result.input_tokens, result.output_tokens) == (SECRET, 5, 77)
    assert len(provider.calls) == 1
    zero_provider = Returns(ok(input_tokens=0, output_tokens=0))  # zero is a valid count
    zero = run(config, zero_provider)
    assert zero.outcome is GenerateOutcome.SUCCEEDED and len(zero_provider.calls) == 1
    logged = {e["event"] for e in events(log_stream)}
    assert logged.isdisjoint(
        {"provider_usage_over_cap", "provider_usage_over_bound", "provider_result_invalid"}
    )


def test_the_real_mock_never_triggers_a_usage_event(config, log_stream):
    for text, cap in (("a", 1), ("é" * 40, 3), ("x" * 500, 500)):
        run(config, MockProvider(), command(max_output_tokens=cap, text=text))
    assert {e["event"] for e in events(log_stream)} == {"provider_call"}


# --------------------------------------------------------------------------- reason


@pytest.mark.parametrize(
    "reason",
    [SECRET, "", "TIMEOUT", "timeout ", 123, 1.5, True, [SECRET], {"a": SECRET}, (SECRET,), b"timeout"],
    ids=repr,
)
def test_an_unrecognized_reason_is_logged_as_unrecognized(config, log_stream, reason):
    for result in (
        ProviderResult(Outcome.UNKNOWN, reason=reason),
        ProviderResult(Outcome.FAILED, reason=reason),
        ok(reason=reason),
    ):
        provider = Returns(result)
        run(config, provider)
        assert len(provider.calls) == 1
    reasons = [e["reason"] for e in named(log_stream, "provider_call")]
    # UNKNOWN and SUCCESS keep the reason they were given, logged as "unrecognized". A FAILED
    # with an unrecognized reason is not trusted at all: it becomes UNKNOWN with the fixed
    # reason `adapter_invalid_result`, so the adapter's value never reaches the log.
    assert reasons == ["unrecognized", "adapter_invalid_result", "unrecognized"]
    assert "SECRET-MARKER" not in log_stream.getvalue()


def test_a_known_reason_is_logged_and_none_stays_none(config, log_stream):
    run(config, Returns(ProviderResult(Outcome.UNKNOWN, reason="timeout")))
    run(config, Returns(ProviderResult(Outcome.FAILED, reason="mock_failed")))
    run(config, Returns(ok()))
    assert [e["reason"] for e in named(log_stream, "provider_call")] == [
        "timeout",
        "mock_failed",
        None,
    ]


@pytest.mark.parametrize("reason", [SECRET, None, "timeout", [SECRET]], ids=["secret", "none", "timeout", "list"])
def test_an_ambiguous_failed_is_logged_by_field_name_only(config, log_stream, reason):
    provider = Returns(ProviderResult(Outcome.FAILED, reason=reason))  # type: ignore[arg-type]
    result = run(config, provider)
    assert result.outcome is GenerateOutcome.UNKNOWN and len(provider.calls) == 1
    (invalid,) = named(log_stream, "provider_result_invalid")
    assert invalid["fields"] == ["reason"]  # the field's name, never its value
    (call,) = named(log_stream, "provider_call")
    assert (call["outcome"], call["reason"]) == ("unknown", "adapter_invalid_result")
    assert "SECRET-MARKER" not in log_stream.getvalue()


def test_every_reason_the_mock_returns_is_in_the_closed_set():
    for behavior in ("fail", "timeout", "unknown"):
        result = asyncio.run(
            MockProvider(behavior).generate(ProviderRequest("m", "x", 1, 1))
        )
        assert result.reason in REASONS


def test_the_non_billable_reasons_are_a_non_empty_subset_of_the_closed_set():
    """Non-empty: otherwise no FAILED could ever release. Subset: a releasable reason must
    also be one the logs recognize."""
    assert NON_BILLABLE_REASONS
    assert NON_BILLABLE_REASONS <= REASONS


def test_the_real_mock_provider_works_end_to_end(config):
    result = run(config, MockProvider())
    assert result.outcome is GenerateOutcome.SUCCEEDED
    assert result.output_tokens <= 77
