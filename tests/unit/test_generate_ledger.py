"""How GenerateService drives the ledger (reserve -> provider -> settle), with a fake ledger.

What the real ledger does with those calls is tested on PostgreSQL."""

from __future__ import annotations

import asyncio

import pytest

from llm_gateway.auth import Principal
from llm_gateway.config import load_config
from llm_gateway.generate import GenerateCommand, GenerateOutcome, GenerateService
from llm_gateway.ledger import (
    BudgetConfigMismatch,
    BudgetExceeded,
    LedgerUnavailable,
    ReportedUsage,
)
from llm_gateway.providers import Outcome, ProviderResult
from tests.unit.fake_ledger import FakeLedger

TEXT = "hello"  # 5 UTF-8 bytes


@pytest.fixture
def config(repo_config_dir):
    return load_config(repo_config_dir)


class Recording:
    """A provider that records the ledger's call list at the moment it is called."""

    def __init__(self, ledger, result=None):
        self.ledger, self.result, self.calls, self.ledger_calls_at_call = ledger, result, [], []

    async def generate(self, request):
        self.calls.append(request)
        self.ledger_calls_at_call.append(list(self.ledger.names))
        return self.result or ProviderResult(Outcome.SUCCESS, "out", 2, 3)


def cmd(requested=256, model="mock-small", tenant="demo-retail", app="product-description-example"):
    return GenerateCommand(Principal("k" * 16, app, tenant), model, TEXT, requested)


def make(config, ledger, provider, pending=None):
    return GenerateService(
        config, {"mock": provider}, 1, ledger=ledger, worker_id="w", pending=pending if pending is not None else set(), grace_seconds=1
    )


def run(service, command):
    return asyncio.run(service.run(command))


def test_the_reservation_is_committed_before_the_provider_is_called_and_settled_after(config):
    ledger = FakeLedger()
    provider = Recording(ledger)
    result = run(make(config, ledger, provider), cmd())
    assert provider.ledger_calls_at_call == [["reserve"]]  # reserved first, nothing else yet
    assert ledger.names == ["reserve", "settle"]
    assert result.outcome is GenerateOutcome.SUCCEEDED and result.cost.state == "settled"


def test_a_success_the_ledger_confirms_as_unknown_is_reported_unknown_without_output(config):
    """The provider answered with in-bound usage, but the ledger kept the request as `unknown`
    (the estimate_exceeded path). The caller must get an unknown outcome: no output, no usage."""
    ledger = FakeLedger()
    ledger.settle_confirms_unknown = True
    provider = Recording(ledger)
    result = run(make(config, ledger, provider), cmd())
    assert result.outcome is GenerateOutcome.UNKNOWN
    assert result.output is None
    assert result.input_tokens is None and result.output_tokens is None
    assert result.cost.state == "unknown" and result.cost.uncertain_micro_usd > 0
    assert len(provider.calls) == 1 and ledger.names == ["reserve", "settle"]  # no retry


@pytest.mark.parametrize("unconfirmed", [False, True])
def test_the_reported_pricing_version_is_the_stored_one_not_the_current_config(
    config, unconfirmed
):
    """The row says 'mock-2025-01'; the configuration now says something else. The response
    must show what the request was priced with."""
    ledger = FakeLedger()
    ledger.row_pricing_version = "mock-2025-01"
    ledger.unconfirmed = unconfirmed
    assert config.pricing_version != "mock-2025-01"
    result = run(make(config, ledger, Recording(ledger)), cmd())
    assert result.cost.pricing_version == "mock-2025-01"
    assert result.cost.state == ("unconfirmed" if unconfirmed else "settled")


@pytest.mark.parametrize(
    "error", [BudgetExceeded("insufficient"), BudgetConfigMismatch(), LedgerUnavailable()]
)
def test_if_the_reserve_fails_the_provider_is_never_called(config, error):
    ledger = FakeLedger()
    ledger.reserve_error = error
    provider = Recording(ledger)
    with pytest.raises(type(error)):
        run(make(config, ledger, provider), cmd())
    assert provider.calls == [] and ledger.names == ["reserve"]


@pytest.mark.parametrize(
    ("requested", "model", "tenant", "app", "cap"),
    [
        (256, "mock-small", "demo-retail", "product-description-example", 256),
        (9999, "mock-small", "demo-retail", "product-description-example", 300),  # tenant
        (9999, "mock-large", "demo-retail", "product-description-example", 300),
        (9999, "mock-small", "demo-docs", "document-summary-example", 200),  # tenant
        (50, "mock-small", "demo-docs", "document-summary-example", 50),  # the request
    ],
)
def test_the_effective_cap_reaches_the_provider_the_estimate_and_the_result(
    config, requested, model, tenant, app, cap
):
    ledger = FakeLedger()
    provider = Recording(ledger)
    result = run(make(config, ledger, provider), cmd(requested, model, tenant, app))
    spec = config.models[model]
    reserve = ledger.calls[0][1]
    assert provider.calls[0].max_output_tokens == reserve.max_output_tokens == cap
    assert result.max_output_tokens == cap
    in_p, out_p = spec.input_micro_usd_per_1k_tokens, spec.output_micro_usd_per_1k_tokens
    assert reserve.estimated_micro_usd == -(-5 * in_p // 1000) + -(-cap * out_p // 1000)
    assert reserve.input_bytes == 5 and reserve.pricing_version == "mock-2026-11"
    assert reserve.budget_limit_micro_usd == config.tenants[tenant].monthly_budget_micro_usd
    assert (reserve.tenant_id, reserve.key_id) == (tenant, "k" * 16)  # from the principal only
    assert reserve.worker_id == "w"


def test_failed_is_released_unknown_is_marked_unknown_and_the_provider_is_called_once(config):
    cases = (
        (Outcome.FAILED, "mock_failed", "release"),  # only a recognized non-billable reason
        (Outcome.UNKNOWN, "timeout", "unknown"),  # an UNKNOWN keeps whatever reason it had
    )
    for outcome, reason, expected in cases:
        ledger = FakeLedger()
        provider = Recording(ledger, ProviderResult(outcome, reason=reason))
        result = run(make(config, ledger, provider), cmd())
        assert ledger.names == ["reserve", expected] and len(provider.calls) == 1
        assert ledger.calls[1][2] == reason  # the closed-set reason becomes error_code
        assert result.output is None


def test_failed_with_a_recognized_non_billable_reason_releases_the_reservation(config):
    ledger = FakeLedger()
    provider = Recording(ledger, ProviderResult(Outcome.FAILED, reason="mock_failed"))
    result = run(make(config, ledger, provider), cmd())
    assert result.outcome is GenerateOutcome.FAILED and result.cost.state == "released"
    assert ledger.names == ["reserve", "release"] and len(provider.calls) == 1
    assert ledger.calls[1][2] == "mock_failed"


UNSAFE_FAILED_REASONS = [
    pytest.param("timeout", id="timeout"),  # recognized, but ambiguous: the call may be billed
    pytest.param(None, id="missing"),
    pytest.param("adapter_timeout", id="orchestrator-code"),
    pytest.param("mock_unknown", id="unknown-code"),
    pytest.param("some-new-error", id="unrecognized"),
    pytest.param("", id="empty"),
    pytest.param("MOCK_FAILED", id="wrong-case"),
    pytest.param(["mock_failed"], id="unhashable-list"),
    pytest.param({"mock_failed": 1}, id="unhashable-dict"),
    pytest.param(1, id="not-a-string"),
]


@pytest.mark.parametrize("reason", UNSAFE_FAILED_REASONS)
def test_failed_without_a_recognized_non_billable_reason_keeps_the_reservation(config, reason):
    """Only positive evidence of non-billing may refund. Everything else is `unknown`: the
    reservation moves to uncertain through the normal unknown path, with the fixed reason."""
    ledger = FakeLedger()
    provider = Recording(ledger, ProviderResult(Outcome.FAILED, reason=reason))
    result = run(make(config, ledger, provider), cmd())
    assert result.outcome is GenerateOutcome.UNKNOWN
    assert result.output is None and result.input_tokens is None
    assert result.cost.state == "unknown"
    assert ledger.names == ["reserve", "unknown"]  # never "release"
    assert ledger.calls[1][2] == "adapter_invalid_result" and ledger.calls[1][3] is None
    assert len(provider.calls) == 1  # no retry of an ambiguous billable call


def test_an_over_bound_success_is_marked_unknown_with_the_reported_usage(config):
    ledger = FakeLedger()
    provider = Recording(ledger, ProviderResult(Outcome.SUCCESS, "out", 99, 3))  # 5 bytes in
    result = run(make(config, ledger, provider), cmd(requested=2))  # cap 2
    assert result.outcome is GenerateOutcome.UNKNOWN and result.output is None
    assert ledger.names == ["reserve", "unknown"]
    _, _res, code, reported = ledger.calls[1]
    assert code == "adapter_invalid_result"
    assert reported == ReportedUsage(99, 3, "both")


def test_a_settlement_that_cannot_be_confirmed_is_reported_as_unconfirmed(config):
    ledger = FakeLedger()
    ledger.unconfirmed = True
    result = run(make(config, ledger, Recording(ledger)), cmd())
    assert result.outcome is GenerateOutcome.SUCCEEDED and result.output == "out"  # still 200
    assert result.cost.state == "unconfirmed"
    assert (result.cost.settled_micro_usd, result.cost.uncertain_micro_usd) == (None, None)


def test_cancellation_marks_unknown_in_a_shielded_task_and_still_propagates(config):
    ledger = FakeLedger()
    ledger.write_delay = 0.2  # the unknown write is slow, so the cancel is delivered mid-write
    started = asyncio.Event
    pending: set = set()

    async def scenario():
        gate = started()

        class Hang:
            calls = 0

            async def generate(self, request):
                Hang.calls += 1
                gate.set()
                await asyncio.sleep(60)

        service = make(config, ledger, Hang(), pending)
        task = asyncio.create_task(service.run(cmd()))
        await gate.wait()
        task.cancel()
        await asyncio.sleep(0.05)  # the write is now in flight
        task.cancel()  # a SECOND cancel while waiting for it: the write must still finish
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pending, "the write survived the second cancellation in its own task"
        await asyncio.wait(set(pending), timeout=5)
        return Hang.calls

    assert asyncio.run(scenario()) == 1
    assert ledger.names == ["reserve", "unknown"]
    assert ledger.calls[1][2] == "cancelled" and ledger.calls[1][3] is None
    assert not pending  # finished tasks leave the set


def test_a_cancelled_request_whose_ledger_write_fails_is_not_resurrected_as_an_error(config):
    class Broken(FakeLedger):
        async def mark_unknown(self, *args, **kwargs):
            raise RuntimeError("database gone")

    ledger = Broken()

    async def scenario():
        gate = asyncio.Event()

        class Hang:
            async def generate(self, request):
                gate.set()
                await asyncio.sleep(60)

        task = asyncio.create_task(make(config, ledger, Hang()).run(cmd()))
        await gate.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # not the RuntimeError
            await task

    asyncio.run(scenario())
