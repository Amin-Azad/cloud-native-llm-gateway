"""POST /v1/generate through the provider interface and the ledger, on real PostgreSQL.

Only fields docs/api/v1.md defines are returned. The ledger-specific behaviour (budgets,
states, cancellation, overflow...) is covered in test_ledger_flow.py.
"""

from __future__ import annotations

import re
import uuid

import pytest

from llm_gateway.providers import Outcome, ProviderResult
from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT, FixedResultProvider

URL = "/v1/generate"
BODY = {"model": "mock-small", "input": "Summarise this."}


def auth(key) -> dict[str, str]:
    return {"Authorization": f"Bearer {key.key}"}


FIELDS = {
    "request_id",
    "model",
    "outcome",
    "output",
    "max_output_tokens",
    "usage",
    "cost",
    "replayed",
    "created_at",
}


def assert_error_with_ledger_fields(body: dict, outcome: str, cost_state: str) -> None:
    """An error that reached the ledger carries `error` plus the generate fields (v1.md)."""
    assert set(body) == FIELDS | {"error"}
    assert body["outcome"] == outcome and body["cost"]["state"] == cost_state
    assert body["output"] is None and body["usage"] is None and body["replayed"] is False


def test_success_returns_exactly_the_documented_fields(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 200
    data = resp.json()
    assert set(data) == FIELDS
    assert data["replayed"] is False
    assert data["cost"]["state"] == "settled"
    assert data["cost"]["pricing_version"] == "mock-2026-11"
    assert uuid.UUID(data["request_id"])
    assert data["model"] == "mock-small"
    assert data["outcome"] == "succeeded"
    assert data["max_output_tokens"] == 256  # the v1 default (below the tenant's 300)
    assert isinstance(data["output"], str) and data["output"]
    assert set(data["usage"]) == {"input_tokens", "output_tokens"}
    assert data["usage"]["output_tokens"] == len(data["output"].split()) <= 256
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", data["created_at"])
    assert len(gateway.spy.calls) == 1


def test_the_output_is_deterministic_for_the_same_input(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    first = gateway.client.post(URL, json=BODY, headers=auth(key)).json()
    second = gateway.client.post(URL, json=BODY, headers=auth(key)).json()
    assert first["output"] == second["output"]
    assert first["usage"] == second["usage"]
    assert first["request_id"] != second["request_id"]


def test_the_requested_cap_reaches_the_provider_and_bounds_the_output(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json={**BODY, "max_output_tokens": 1}, headers=auth(key))
    assert resp.status_code == 200
    assert resp.json()["usage"]["output_tokens"] == 1
    assert gateway.spy.calls[0].max_output_tokens == 1


def test_a_failed_provider_is_502_provider_error_and_called_once(make_gateway, insert_key):
    gateway = make_gateway("fail")
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 502
    assert_error_with_ledger_fields(resp.json(), "failed", "released")
    assert resp.json()["error"]["code"] == "provider_error"
    assert len(gateway.spy.calls) == 1  # no automatic retry


@pytest.mark.parametrize("behavior", ["timeout", "unknown"])
def test_an_ambiguous_provider_is_504_outcome_unknown_and_called_once(
    make_gateway, insert_key, behavior
):
    gateway = make_gateway(behavior)
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 504
    assert_error_with_ledger_fields(resp.json(), "unknown", "unknown")
    assert resp.json()["error"]["code"] == "outcome_unknown"
    assert len(gateway.spy.calls) == 1  # no automatic retry of an ambiguous billable call


@pytest.mark.parametrize(
    "result",
    [
        ProviderResult(Outcome.SUCCESS, "text", None, 1),  # usage missing
        ProviderResult(Outcome.SUCCESS, "text", 1, True),  # bool is not a count
        ProviderResult(Outcome.SUCCESS, "text", -1, 1),
        ProviderResult(Outcome.SUCCESS, None, 1, 1),  # no text
        ProviderResult("success", "text", 1, 1),  # outcome is not an Outcome
        None,  # not a ProviderResult at all
    ],
)
def test_a_malformed_provider_result_is_504_outcome_unknown_and_called_once(
    make_gateway, insert_key, result
):
    gateway = make_gateway(provider=FixedResultProvider(result))
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 504
    assert_error_with_ledger_fields(resp.json(), "unknown", "unknown")
    assert resp.json()["error"]["code"] == "outcome_unknown"
    assert len(gateway.spy.calls) == 1


@pytest.mark.parametrize(
    ("result", "event"),
    [
        (ProviderResult(Outcome.SUCCESS, "tok1 tok2", 3, 2), "provider_usage_over_cap"),
        (ProviderResult(Outcome.SUCCESS, "tok1", 16, 1), "provider_usage_over_bound"),  # 15 bytes
    ],
    ids=["output over the cap", "input over the byte length"],
)
def test_over_bound_usage_is_504_outcome_unknown_with_no_output(
    make_gateway, insert_key, log_stream, result, event
):
    gateway = make_gateway(provider=FixedResultProvider(result))
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json={**BODY, "max_output_tokens": 1}, headers=auth(key))
    assert resp.status_code == 504
    assert_error_with_ledger_fields(resp.json(), "unknown", "unknown")  # no output, no usage
    assert resp.json()["error"]["code"] == "outcome_unknown"
    assert "tok1" not in resp.text
    assert len(gateway.spy.calls) == 1  # no retry
    assert event in log_stream.getvalue()


def test_usage_exactly_at_the_bounds_is_200(make_gateway, insert_key):
    result = ProviderResult(Outcome.SUCCESS, "tok1", 15, 1)  # 15 bytes in, cap 1
    gateway = make_gateway(provider=FixedResultProvider(result))
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json={**BODY, "max_output_tokens": 1}, headers=auth(key))
    assert resp.status_code == 200
    assert resp.json()["outcome"] == "succeeded"
    assert resp.json()["usage"] == {"input_tokens": 15, "output_tokens": 1}
    assert len(gateway.spy.calls) == 1


def test_rejections_never_reach_the_provider(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    gateway.client.post(URL, json=BODY)  # 401: no key
    gateway.client.post(URL, json={**BODY, "tenant_id": "x"}, headers=auth(key))  # 422
    gateway.client.post(URL, content=b"{", headers={**auth(key), "content-type": "application/json"})
    gateway.client.post(URL, json={**BODY, "model": "nope"}, headers=auth(key))  # 403
    assert gateway.spy.calls == []
