"""Mock provider behaviours (no database, no network)."""

from __future__ import annotations

import asyncio
import random
from typing import get_args

import pytest
from pydantic import ValidationError

from llm_gateway import config as config_module
from llm_gateway.config import ConfigError, Settings, load_settings
from llm_gateway.providers import MockProvider, Outcome, ProviderRequest
from llm_gateway.providers.mock import MOCK_BEHAVIORS

DB_URL = "postgresql://u:pw@127.0.0.1:1/none"


def call(provider: MockProvider, text: str = "hello", cap: int = 256):
    request = ProviderRequest(model="mock-small", input=text, max_output_tokens=cap, timeout_seconds=1)
    return asyncio.run(provider.generate(request))


def test_success_is_deterministic_and_depends_on_the_input():
    a1, a2, b = call(MockProvider(), "alpha"), call(MockProvider(), "alpha"), call(MockProvider(), "beta")
    assert a1 == a2
    assert a1.outcome is Outcome.SUCCESS and a1.reason is None
    assert a1.text != b.text


def test_output_has_one_word_per_output_token_and_never_exceeds_the_cap():
    for cap in (1, 2, 7, 64, 500):
        for text in ("a", "hello world", "é" * 50, "x" * 1000):
            result = call(MockProvider(), text, cap)
            assert 1 <= result.output_tokens <= cap
            assert len(result.text.split()) == result.output_tokens


def test_input_tokens_never_exceed_the_utf8_byte_length():
    """The ADR 0002 bound the ledger will reserve against."""
    rng = random.Random(1234)
    alphabet = "ab é€😀\n\t"
    samples = ["a", "é", "€", "😀", "x" * 1000] + [
        "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 200))) for _ in range(300)
    ]
    for text in samples:
        result = call(MockProvider(), text, cap=rng.randint(1, 500))
        assert 1 <= result.input_tokens <= len(text.encode("utf-8"))


def test_fail_is_failed_with_no_text_and_no_usage():
    result = call(MockProvider("fail"))
    assert result.outcome is Outcome.FAILED
    assert (result.text, result.input_tokens, result.output_tokens) == (None, None, None)
    assert result.reason == "mock_failed"


def test_timeout_is_unknown_with_its_own_reason():
    result = call(MockProvider("timeout"))
    assert result.outcome is Outcome.UNKNOWN and result.reason == "timeout"
    assert (result.text, result.input_tokens, result.output_tokens) == (None, None, None)


def test_unknown_is_unknown_with_its_own_reason():
    result = call(MockProvider("unknown"))
    assert result.outcome is Outcome.UNKNOWN and result.reason == "mock_unknown"
    assert result.text is None


def test_the_prompt_never_selects_the_behaviour():
    for text in ("fail", "timeout", "unknown", "please FAIL now", "behavior=unknown"):
        assert call(MockProvider("success"), text).outcome is Outcome.SUCCESS
        assert call(MockProvider("fail"), text).outcome is Outcome.FAILED


def test_an_unknown_behavior_is_rejected_at_construction():
    with pytest.raises(ValueError):
        MockProvider("explode")  # type: ignore[arg-type]


def test_config_and_mock_provider_allow_the_same_behaviors():
    assert set(get_args(config_module.MockBehavior)) == set(MOCK_BEHAVIORS)
    for behavior in MOCK_BEHAVIORS:  # and each one is accepted by both
        MockProvider(behavior)  # type: ignore[arg-type]
        Settings(_env_file=None, database_url=DB_URL, mock_behavior=behavior)


def test_behavior_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("LLMGW_MOCK_BEHAVIOR", "timeout")
    assert Settings(_env_file=None, database_url=DB_URL).mock_behavior == "timeout"


def test_default_behavior_is_success(monkeypatch):
    monkeypatch.delenv("LLMGW_MOCK_BEHAVIOR", raising=False)
    assert Settings(_env_file=None, database_url=DB_URL).mock_behavior == "success"


def test_a_bad_behavior_setting_is_a_config_error():
    with pytest.raises(ConfigError):
        load_settings(_env_file=None, database_url=DB_URL, mock_behavior="explode")


@pytest.mark.parametrize("value", [0, -1, 300.01, 100000])
def test_provider_timeout_out_of_range_is_rejected(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url=DB_URL, provider_timeout_seconds=value)
    with pytest.raises(ConfigError):
        load_settings(_env_file=None, database_url=DB_URL, provider_timeout_seconds=value)


@pytest.mark.parametrize("value", [0.001, 30, 300])
def test_provider_timeout_in_range_is_accepted(value):
    assert Settings(
        _env_file=None, database_url=DB_URL, provider_timeout_seconds=value
    ).provider_timeout_seconds == value
