"""Idempotency without a database: the payload hash, the header parser, and how the orchestrator
treats a replay (ADR 0002). What the ledger does with a key is tested on PostgreSQL."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timezone

import pytest

from llm_gateway.auth import Principal
from llm_gateway.config import load_config
from llm_gateway.generate import GenerateCommand, GenerateOutcome, GenerateService
from llm_gateway.idempotency import (
    InvalidIdempotencyKey,
    canonical_payload,
    parse_idempotency_key,
    payload_hash,
)
from llm_gateway.ledger import IdempotencyKeyReused, IdempotentReplay, StoredRequest
from tests.unit.fake_ledger import FakeLedger

# --------------------------------------------------------------------------- payload hash


def test_the_canonical_form_and_hash_are_pinned():
    # sort_keys, compact separators, ensure_ascii=False, UTF-8. Cross-checked with sha256sum.
    assert (
        canonical_payload("mock-small", "hi", 256)
        == b'{"input":"hi","max_output_tokens":256,"model":"mock-small"}'
    )
    assert (
        payload_hash("mock-small", "hi", 256)
        == "7941fd6d4098e6ce245c9d7439084320470228371a6edd705017e7a732044d34"
    )


def test_non_ascii_and_escapes_are_hashed_as_utf8_not_ascii_escapes():
    assert canonical_payload("mock-small", 'héllo "x"\n', 256) == (
        b'{"input":"h\xc3\xa9llo \\"x\\"\\n","max_output_tokens":256,"model":"mock-small"}'
    )
    assert (
        payload_hash("mock-small", 'héllo "x"\n', 256)
        == "57c4bd4eaca434f8fc7f9493a184a8021cf65d186be97cfad8be14e098a635bb"
    )


def test_every_field_is_part_of_the_identity():
    base = payload_hash("mock-small", "hi", 256)
    assert payload_hash("mock-large", "hi", 256) != base
    assert payload_hash("mock-small", "hi!", 256) != base
    assert payload_hash("mock-small", "hi", 255) != base


def test_field_boundaries_cannot_be_confused():
    # A delimiter-based encoding could make these collide; canonical JSON cannot.
    assert payload_hash("a", "b|c", 1) != payload_hash("a|b", "c", 1)
    assert payload_hash("a", '","max_output_tokens":1,"x":"', 1) != payload_hash("a", "", 1)


def test_the_hash_is_64_lowercase_hex_and_contains_no_content():
    h = payload_hash("mock-small", "PRIVATE-TEXT", 256)
    assert re.fullmatch(r"[0-9a-f]{64}", h)
    assert "PRIVATE" not in h


# --------------------------------------------------------------------------- header parser


def test_an_absent_header_is_no_key():
    assert parse_idempotency_key([]) is None


@pytest.mark.parametrize("key", ["a", "k" * 128, "550e8400-e29b-41d4-a716-446655440000", "!~"])
def test_valid_keys_are_returned_unchanged(key):
    assert parse_idempotency_key([key]) == key


@pytest.mark.parametrize(
    "values",
    [
        [""],
        ["k" * 129],
        ["has space"],
        [" lead"],
        ["trail "],
        ["tab\there"],
        ["new\nline"],
        ["nul\x00"],
        ["del\x7f"],
        ["héllo"],
        ["emoji-\U0001f600"],
        ["a", "b"],
        ["a", "a"],
    ],
    ids=lambda v: repr(v)[:30],
)
def test_invalid_keys_are_rejected_without_carrying_the_value(values):
    with pytest.raises(InvalidIdempotencyKey) as info:
        parse_idempotency_key(values)
    assert not info.value.args  # nothing from the header can leak through the exception


# --------------------------------------------------------------------------- orchestrator


def _stored(state: str, **kw) -> StoredRequest:
    defaults = dict(
        request_id="6f1c0000-0000-4000-8000-000000000001",
        state=state,
        model="mock-small",
        max_output_tokens=200,
        estimated_micro_usd=312,
        settled_micro_usd=None,
        uncertain_micro_usd=None,
        pricing_version="mock-2026-11",
        budget_period=date(2026, 10, 1),
        created_at=datetime(2026, 10, 31, 23, 59, tzinfo=timezone.utc),
    )
    return StoredRequest(**{**defaults, **kw})


class CountingProvider:
    def __init__(self) -> None:
        self.calls = []

    async def generate(self, request):  # pragma: no cover - must never run in these tests
        self.calls.append(request)
        raise AssertionError("the provider must not be called")


def _service(repo_config_dir, ledger, provider):
    return GenerateService(
        load_config(repo_config_dir), {"mock": provider}, 1, ledger=ledger, worker_id="w",
        pending=set(), grace_seconds=1,
    )  # fmt: skip


def _cmd(key="k1", requested=256):
    principal = Principal("k" * 16, "product-description-example", "demo-retail")
    return GenerateCommand(principal, "mock-small", "hello", requested, key)


@pytest.mark.parametrize(
    ("record", "outcome", "settled", "uncertain"),
    [
        (_stored("settled", settled_micro_usd=66), GenerateOutcome.SUCCEEDED, 66, 0),
        (_stored("released"), GenerateOutcome.FAILED, 0, 0),
        (_stored("unknown", uncertain_micro_usd=400), GenerateOutcome.UNKNOWN, 0, 400),
        (_stored("reserved"), GenerateOutcome.IN_PROGRESS, 0, 0),
    ],
    ids=["settled", "released", "unknown", "reserved"],
)
def test_a_replay_is_answered_from_the_stored_row_without_a_provider_call(
    repo_config_dir, record, outcome, settled, uncertain
):
    ledger, provider = FakeLedger(), CountingProvider()
    ledger.reserve_error = IdempotentReplay(record)
    result = asyncio.run(_service(repo_config_dir, ledger, provider).run(_cmd()))
    assert provider.calls == [] and ledger.names == ["reserve"]  # nothing settled or released
    assert result.replayed is True and result.outcome is outcome
    assert result.request_id == record.request_id and result.created_at == record.created_at
    assert result.model == "mock-small" and result.max_output_tokens == 200
    assert result.output is None and result.input_tokens is None and result.output_tokens is None
    cost = result.cost
    assert (cost.state, cost.estimated_micro_usd) == (record.state, 312)
    assert (cost.settled_micro_usd, cost.uncertain_micro_usd) == (settled, uncertain)
    assert (cost.pricing_version, cost.budget_period) == ("mock-2026-11", "2026-10")


def test_a_reused_key_propagates_and_never_reaches_the_provider(repo_config_dir):
    ledger, provider = FakeLedger(), CountingProvider()
    ledger.reserve_error = IdempotencyKeyReused()
    with pytest.raises(IdempotencyKeyReused):
        asyncio.run(_service(repo_config_dir, ledger, provider).run(_cmd()))
    assert provider.calls == []


def test_the_reserve_command_carries_the_key_and_the_hash_of_the_request_as_made(repo_config_dir):
    ledger = FakeLedger()

    class Ok:
        calls: list = []

        async def generate(self, request):
            from llm_gateway.providers import Outcome, ProviderResult

            return ProviderResult(Outcome.SUCCESS, "o", 1, 1)

    # 400 is requested, but demo-retail allows at most 300: the effective cap (stored on the
    # row) differs from the requested value, and the hash must use the requested one.
    asyncio.run(_service(repo_config_dir, ledger, Ok()).run(_cmd("key-1", requested=400)))
    cmd = ledger.calls[0][1]
    assert cmd.idempotency_key == "key-1"
    assert cmd.max_output_tokens == 300  # effective cap, stored on the row
    assert cmd.payload_hash == payload_hash("mock-small", "hello", 400)  # the REQUESTED value


def test_a_request_without_a_key_has_no_hash(repo_config_dir):
    ledger = FakeLedger()

    class Ok:
        async def generate(self, request):
            from llm_gateway.providers import Outcome, ProviderResult

            return ProviderResult(Outcome.SUCCESS, "o", 1, 1)

    asyncio.run(_service(repo_config_dir, ledger, Ok()).run(_cmd(key=None)))
    cmd = ledger.calls[0][1]
    assert cmd.idempotency_key is None and cmd.payload_hash is None
