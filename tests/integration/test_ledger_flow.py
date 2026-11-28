"""POST /v1/generate and GET /v1/usage through the real ledger, on real PostgreSQL.

Every test that uses a gateway is also checked, at teardown, against the accounting invariant:
each budget counter equals the sum of its request rows (tests/integration/conftest.py).
"""

from __future__ import annotations

import pytest

from llm_gateway.ledger import cost_micro_usd
from llm_gateway.providers import Outcome, ProviderResult, ProviderRequest
from tests.integration.conftest import (
    DOCS_APP,
    DOCS_TENANT,
    RETAIL_APP,
    RETAIL_TENANT,
    FixedResultProvider,
)
from tests.integration.ledger_support import (
    BIGINT_MAX,
    IN_PRICE,
    OUT_PRICE,
    FaultPool,
    all_requests,
    counters,
    current_period,
    request_row,
    seed_period,
)

URL = "/v1/generate"
INPUT = "Summarise this."  # 15 bytes
BODY = {"model": "mock-small", "input": INPUT}
LIMIT = 5_000_000  # demo-retail, config/tenants/demo-retail.yaml


def auth(key) -> dict[str, str]:
    return {"Authorization": f"Bearer {key.key}"}


def estimate(cap: int, input_bytes: int = 15) -> int:
    """ADR 0002: ceil per component, input tokens = UTF-8 bytes, output = effective cap."""
    return cost_micro_usd(input_bytes, cap, IN_PRICE, OUT_PRICE)


class Sequence:
    """Returns the given results one per call (the last one repeats); records every call."""

    def __init__(self, *results) -> None:
        self.results = list(results)
        self.calls: list[ProviderRequest] = []

    async def generate(self, request):
        self.calls.append(request)
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def success(input_tokens: int, output_tokens: int) -> ProviderResult:
    return ProviderResult(Outcome.SUCCESS, "tok1", input_tokens, output_tokens)


# --------------------------------------------------------------------------- budget


def test_under_budget_settles_and_the_difference_is_released(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 200
    data = resp.json()
    cost = data["cost"]
    expected = cost_micro_usd(
        data["usage"]["input_tokens"], data["usage"]["output_tokens"], IN_PRICE, OUT_PRICE
    )
    assert cost["state"] == "settled"
    assert cost["estimated_micro_usd"] == estimate(256) == 392
    assert cost["settled_micro_usd"] == expected < cost["estimated_micro_usd"]
    assert cost["uncertain_micro_usd"] == 0
    assert cost["budget_period"] == f"{current_period(pg):%Y-%m}"
    # The reservation is gone from `reserved`; only the real cost remains.
    assert counters(pg, RETAIL_TENANT) == {
        "reserved": 0,
        "settled": expected,
        "uncertain": 0,
        "limit": LIMIT,
    }
    row = request_row(pg, data["request_id"])
    assert (row["state"], row["settled_micro_usd"], row["estimated_micro_usd"]) == (
        "settled",
        expected,
        392,
    )
    assert row["uncertain_micro_usd"] is None and row["cost_anomaly"] is False
    assert row["budget_period"] == current_period(pg)
    assert row["pricing_version"] == "mock-2026-11"
    assert (row["input_price_micro_usd_per_1k"], row["output_price_micro_usd_per_1k"]) == (
        IN_PRICE,
        OUT_PRICE,
    )
    assert (row["tenant_id"], row["app_id"], row["key_id"]) == (
        RETAIL_TENANT,
        RETAIL_APP,
        key.key_id,
    )
    assert (row["input_tokens"], row["output_tokens"]) == (
        data["usage"]["input_tokens"],
        data["usage"]["output_tokens"],
    )


def test_over_budget_is_402_with_no_row_and_no_provider_call(gateway, insert_key, pg):
    gateway.check_invariants = False  # the counters are seeded by hand
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_period(pg, RETAIL_TENANT, current_period(pg), reserved=LIMIT - 391)  # 1 micro-USD short
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 402
    assert resp.json()["error"]["code"] == "budget_exceeded"
    assert gateway.spy.calls == []
    assert all_requests(pg) == []
    assert counters(pg, RETAIL_TENANT)["reserved"] == LIMIT - 391  # untouched


def test_a_request_that_exactly_fits_is_admitted(gateway, insert_key, pg):
    gateway.check_invariants = False
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_period(pg, RETAIL_TENANT, current_period(pg), reserved=LIMIT - 392)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 200
    assert len(gateway.spy.calls) == 1


def test_a_tenants_budget_does_not_block_another_tenant(gateway, insert_key, pg):
    gateway.check_invariants = False
    retail, docs = insert_key(RETAIL_APP, RETAIL_TENANT), insert_key(DOCS_APP, DOCS_TENANT)
    seed_period(pg, RETAIL_TENANT, current_period(pg), reserved=LIMIT)  # retail is full
    assert gateway.client.post(URL, json=BODY, headers=auth(retail)).status_code == 402
    assert gateway.client.post(URL, json=BODY, headers=auth(docs)).status_code == 200


# --------------------------------------------------------------------------- outcomes


def test_a_failed_provider_releases_the_reservation(make_gateway, insert_key, pg):
    gateway = make_gateway("fail")
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 502
    assert resp.json()["cost"]["state"] == "released"
    assert (resp.json()["cost"]["settled_micro_usd"], resp.json()["cost"]["uncertain_micro_usd"]) == (0, 0)
    row = request_row(pg, resp.json()["request_id"])
    assert (row["state"], row["error_code"], row["settled_micro_usd"]) == ("released", "mock_failed", None)
    assert counters(pg, RETAIL_TENANT) == {"reserved": 0, "settled": 0, "uncertain": 0, "limit": LIMIT}


@pytest.mark.parametrize("behavior", ["unknown", "timeout"])
def test_an_unknown_outcome_keeps_the_reservation_as_uncertain(
    make_gateway, insert_key, pg, behavior
):
    gateway = make_gateway(behavior)
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 504
    cost = resp.json()["cost"]
    assert (cost["state"], cost["settled_micro_usd"], cost["uncertain_micro_usd"]) == (
        "unknown",
        0,
        392,
    )
    assert len(gateway.spy.calls) == 1  # no automatic retry
    row = request_row(pg, resp.json()["request_id"])
    assert (row["state"], row["uncertain_micro_usd"], row["estimated_micro_usd"]) == ("unknown", 392, 392)
    assert row["settled_micro_usd"] is None and row["cost_anomaly"] is False
    assert row["reported_input_tokens"] is None and row["usage_breach"] is None
    # Not released: it still counts, as uncertain, and it reduces what the tenant can spend.
    assert counters(pg, RETAIL_TENANT) == {"reserved": 0, "settled": 0, "uncertain": 392, "limit": LIMIT}
    usage = gateway.client.get("/v1/usage", headers=auth(key)).json()
    assert usage["uncertain_micro_usd"] == 392 and usage["available_micro_usd"] == LIMIT - 392


# --------------------------------------------------------------------------- over-bound usage


@pytest.mark.parametrize(
    ("in_tok", "out_tok", "breach"),
    [(3, 2, "output_cap"), (16, 1, "input_bound"), (99, 99, "both")],
    ids=["output over cap", "input over bytes", "both"],
)
def test_over_bound_usage_is_stored_on_the_row_and_booked_at_least_the_estimate(
    make_gateway, insert_key, pg, in_tok, out_tok, breach
):
    gateway = make_gateway(provider=FixedResultProvider(success(in_tok, out_tok)))
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json={**BODY, "max_output_tokens": 1}, headers=auth(key))
    assert resp.status_code == 504 and resp.json()["output"] is None
    e = estimate(1)
    reported = cost_micro_usd(in_tok, out_tok, IN_PRICE, OUT_PRICE)
    booked = max(e, reported)  # ADR 0002: never less than the estimate, more if it cost more
    row = request_row(pg, resp.json()["request_id"])
    assert row["state"] == "unknown" and row["error_code"] == "adapter_invalid_result"
    assert (row["reported_input_tokens"], row["reported_output_tokens"]) == (in_tok, out_tok)
    assert row["reported_cost_micro_usd"] == reported and row["usage_breach"] == breach
    assert row["uncertain_micro_usd"] == booked and row["estimated_micro_usd"] == e
    assert row["cost_anomaly"] is (reported > e)
    assert row["input_tokens"] is None and row["settled_micro_usd"] is None
    assert resp.json()["cost"]["uncertain_micro_usd"] == booked
    assert counters(pg, RETAIL_TENANT) == {"reserved": 0, "settled": 0, "uncertain": booked, "limit": LIMIT}


def test_a_cost_that_fits_but_exceeds_the_limit_blocks_the_tenant_through_the_counters(
    make_gateway, insert_key, pg
):
    provider = Sequence(success(3, 10**12), success(1, 1))  # 1.5e12 micro-USD >> the 5e6 limit
    gateway = make_gateway(provider=provider)
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    first = gateway.client.post(URL, json={**BODY, "max_output_tokens": 1}, headers=auth(key))
    assert first.status_code == 504
    booked = cost_micro_usd(3, 10**12, IN_PRICE, OUT_PRICE)
    assert counters(pg, RETAIL_TENANT)["uncertain"] == booked > LIMIT
    usage = gateway.client.get("/v1/usage", headers=auth(key)).json()
    assert usage["available_micro_usd"] == LIMIT - booked < 0
    assert gateway.client.post(URL, json=BODY, headers=auth(key)).status_code == 402
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    ("in_tok", "out_tok", "counts_stored"),
    [
        (10**30, 10**30, False),  # the counts themselves do not fit bigint
        (3, 9 * 10**18, True),  # the counts fit, the COST (1.35e19 micro-USD) does not
        (BIGINT_MAX + 1, 1, False),  # one past bigint
    ],
    ids=["counts overflow", "cost overflows", "count one past bigint"],
)
def test_unrepresentable_over_bound_usage_books_the_estimate_flags_it_and_fails_closed(
    make_gateway, insert_key, pg, in_tok, out_tok, counts_stored
):
    provider = Sequence(success(in_tok, out_tok), success(1, 1))
    gateway = make_gateway(provider=provider)
    retail, docs = insert_key(RETAIL_APP, RETAIL_TENANT), insert_key(DOCS_APP, DOCS_TENANT)
    resp = gateway.client.post(URL, json={**BODY, "max_output_tokens": 1}, headers=auth(retail))
    assert resp.status_code == 504
    e = estimate(1)
    row = request_row(pg, resp.json()["request_id"])
    assert row["state"] == "unknown" and row["uncertain_micro_usd"] == e  # estimate preserved
    assert row["cost_anomaly"] is True
    assert row["usage_breach"] == ("input_bound" if out_tok == 1 else "both" if in_tok > 15 else "output_cap")
    assert row["reported_cost_micro_usd"] is None
    # A count that fits bigint is kept as evidence; one that does not is NULL, the breach is not.
    assert (row["reported_input_tokens"] is not None) is counts_stored
    assert row["reported_output_tokens"] == (None if out_tok > BIGINT_MAX else out_tok)
    assert counters(pg, RETAIL_TENANT)["uncertain"] == e
    # Spend that cannot be quantified: this tenant and period fail closed, no provider call...
    again = gateway.client.post(URL, json=BODY, headers=auth(retail))
    assert again.status_code == 402 and again.json()["error"]["code"] == "budget_exceeded"
    assert len(provider.calls) == 1
    # ...and tenant isolation holds: another tenant is unaffected.
    assert gateway.client.post(URL, json=BODY, headers=auth(docs)).status_code == 200
    assert len(provider.calls) == 2


# --------------------------------------------------------------------------- fail closed


@pytest.mark.parametrize(
    ("mode", "expected_rows"),
    [("commit_then_raise", 1), ("rollback_then_raise", 0)],
    ids=["committed but unconfirmed", "rolled back"],
)
def test_an_ambiguous_reserve_commit_is_503_and_the_provider_is_never_called(
    gateway, insert_key, pg, mode, expected_rows
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    ledger = gateway.app.state.ledger
    ledger.pool = FaultPool(gateway.app.state.db.pool, commit_modes={1: mode})
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "ledger_unavailable"
    assert gateway.spy.calls == []
    rows = all_requests(pg)
    assert len(rows) == expected_rows
    if rows:  # nothing is refunded: the possible reservation stays `reserved` and counted
        assert rows[0]["state"] == "reserved"
        assert counters(pg, RETAIL_TENANT)["reserved"] == rows[0]["estimated_micro_usd"]


def test_ledger_down_is_503_and_the_provider_is_not_called(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)  # authentication still works (own pool)
    gateway.app.state.ledger.pool = FaultPool(
        gateway.app.state.db.pool, fail_connections_from=1
    )
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "ledger_unavailable"
    assert gateway.spy.calls == []
    assert all_requests(pg) == []


def test_budget_config_mismatch_is_503_and_changes_nothing(gateway, insert_key, pg):
    gateway.check_invariants = False
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_period(pg, RETAIL_TENANT, current_period(pg), limit=LIMIT + 1)  # another process's config
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "budget_config_mismatch"
    assert gateway.spy.calls == [] and all_requests(pg) == []
    assert counters(pg, RETAIL_TENANT)["limit"] == LIMIT + 1  # the stored limit is never overwritten


# --------------------------------------------------------------------------- settlement failures


def test_settle_whose_commit_was_lost_after_committing_is_read_back_and_counted_once(
    gateway, insert_key, pg
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    ledger = gateway.app.state.ledger
    ledger.pool = FaultPool(gateway.app.state.db.pool, commit_modes={2: "commit_then_raise"})
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 200 and resp.json()["cost"]["state"] == "settled"
    assert len(gateway.spy.calls) == 1  # a settle retry never repeats the provider call
    row = request_row(pg, resp.json()["request_id"])
    assert counters(pg, RETAIL_TENANT)["settled"] == row["settled_micro_usd"]  # not twice


def test_settle_whose_commit_was_rolled_back_is_retried_and_counted_once(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    ledger = gateway.app.state.ledger
    ledger.pool = FaultPool(gateway.app.state.db.pool, commit_modes={2: "rollback_then_raise"})
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == 200 and resp.json()["cost"]["state"] == "settled"
    assert len(gateway.spy.calls) == 1
    row = request_row(pg, resp.json()["request_id"])
    assert counters(pg, RETAIL_TENANT)["settled"] == row["settled_micro_usd"]


@pytest.mark.parametrize(
    ("behavior", "status"), [("success", 200), ("fail", 502), ("unknown", 504)]
)
def test_an_unconfirmable_settlement_keeps_the_reservation_and_is_never_a_refund(
    make_gateway, insert_key, pg, behavior, status
):
    gateway = make_gateway(behavior)
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    gateway.app.state.ledger.pool = FaultPool(
        gateway.app.state.db.pool, always=(2, "rollback_then_raise")
    )
    resp = gateway.client.post(URL, json=BODY, headers=auth(key))
    assert resp.status_code == status  # the HTTP status follows the provider outcome
    cost = resp.json()["cost"]
    assert cost["state"] == "unconfirmed"
    assert (cost["settled_micro_usd"], cost["uncertain_micro_usd"]) == (None, None)
    assert (resp.json()["output"] is not None) is (behavior == "success")  # 200 keeps the output
    assert len(gateway.spy.calls) == 1  # three settle attempts, ONE provider call
    (row,) = all_requests(pg)
    assert row["state"] == "reserved"  # nothing refunded, nothing lost
    assert counters(pg, RETAIL_TENANT)["reserved"] == row["estimated_micro_usd"]


def test_no_connection_is_held_while_the_provider_runs(make_gateway, insert_key):
    seen = {}

    class Probe:
        calls: list = []

        async def generate(self, request):
            stats = probe_gateway.app.state.db.pool.get_stats()
            seen.update(size=stats["pool_size"], available=stats["pool_available"])
            return ProviderResult(Outcome.SUCCESS, "tok1", 1, 1)

    probe_gateway = make_gateway(provider=Probe())
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    assert probe_gateway.client.post(URL, json=BODY, headers=auth(key)).status_code == 200
    # Every pooled connection was back in the pool (no open reserve or settle transaction).
    assert seen["size"] >= 1 and seen["available"] == seen["size"]


# --------------------------------------------------------------------------- input size


def test_input_over_the_byte_limit_is_413_before_any_reserve(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)  # limit: 4000 UTF-8 bytes
    # 2001 characters but 4002 bytes: the limit is bytes, not characters.
    resp = gateway.client.post(URL, json={**BODY, "input": "é" * 2001}, headers=auth(key))
    assert resp.status_code == 413 and resp.json()["error"]["code"] == "input_too_large"
    assert gateway.spy.calls == [] and all_requests(pg) == []


def test_input_exactly_at_the_byte_limit_is_admitted(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json={**BODY, "input": "é" * 2000}, headers=auth(key))
    assert resp.status_code == 200
    assert len(gateway.spy.calls) == 1


def test_a_body_larger_than_the_cap_is_413_in_every_framing(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    headers = {**auth(key), "content-type": "application/json"}
    too_big = b'{"model":"mock-small","input":"' + b"a" * 60_000 + b'"}'  # cap: 6*4000+16384

    # Content-Length announces more than the cap.
    assert gateway.client.post(URL, content=too_big, headers=headers).status_code == 413

    # Chunked: no Content-Length at all, so only the bytes actually received can be counted.
    def chunks():
        yield b'{"model":"mock-small","input":"'
        for _ in range(60):
            yield b"a" * 1000
        yield b'"}'

    resp = gateway.client.post(URL, content=chunks(), headers=headers)
    assert resp.status_code == 413 and resp.json()["error"]["code"] == "input_too_large"
    assert gateway.spy.calls == [] and all_requests(pg) == []


def test_escaped_input_within_the_limit_is_not_mistaken_for_an_oversized_body(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    # 4000 NUL bytes: 4000 bytes of input, but 24000 bytes of JSON ("\u0000" x 4000).
    resp = gateway.client.post(URL, json={**BODY, "input": "\x00" * 4000}, headers=auth(key))
    assert resp.status_code == 200


def test_a_lone_surrogate_is_422_not_a_server_error(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(
        URL,
        content=b'{"model":"mock-small","input":"\\ud800"}',
        headers={**auth(key), "content-type": "application/json"},
    )
    assert resp.status_code == 422 and gateway.spy.calls == []


def test_an_oversized_body_without_a_key_is_401_and_never_read(gateway):
    resp = gateway.client.post(URL, content=b"a" * 100_000, headers={"content-type": "application/json"})
    assert resp.status_code == 401


# --------------------------------------------------------------------------- effective cap


@pytest.mark.parametrize(
    ("app", "tenant", "model", "requested", "expected"),
    [
        (RETAIL_APP, RETAIL_TENANT, "mock-small", 5000, 300),  # tenant 300 < model 500
        (RETAIL_APP, RETAIL_TENANT, "mock-small", 100, 100),  # the request is the smallest
        (RETAIL_APP, RETAIL_TENANT, "mock-large", 5000, 300),
        (DOCS_APP, DOCS_TENANT, "mock-small", 5000, 200),  # tenant 200
    ],
)
def test_the_effective_cap_is_what_the_provider_and_the_estimate_use(
    gateway, insert_key, pg, app, tenant, model, requested, expected
):
    key = insert_key(app, tenant)
    resp = gateway.client.post(
        URL,
        json={"model": model, "input": INPUT, "max_output_tokens": requested},
        headers=auth(key),
    )
    assert resp.status_code == 200
    assert gateway.spy.calls[0].max_output_tokens == expected
    assert resp.json()["max_output_tokens"] == expected
    row = request_row(pg, resp.json()["request_id"])
    assert row["max_output_tokens"] == expected and row["input_bytes"] == 15
    assert resp.json()["usage"]["output_tokens"] <= expected


# --------------------------------------------------------------------------- /v1/usage


def test_usage_shows_only_the_callers_own_tenant(gateway, insert_key, pg):
    retail, docs = insert_key(RETAIL_APP, RETAIL_TENANT), insert_key(DOCS_APP, DOCS_TENANT)
    for _ in range(2):
        assert gateway.client.post(URL, json=BODY, headers=auth(retail)).status_code == 200
    assert gateway.client.post(URL, json=BODY, headers=auth(docs)).status_code == 200

    mine = gateway.client.get("/v1/usage", headers=auth(retail)).json()
    other = gateway.client.get("/v1/usage", headers=auth(docs)).json()
    assert mine["tenant_id"] == RETAIL_TENANT and other["tenant_id"] == DOCS_TENANT
    assert mine["requests"] == {"reserved": 0, "settled": 2, "released": 0, "unknown": 0}
    assert other["requests"] == {"reserved": 0, "settled": 1, "released": 0, "unknown": 0}
    assert mine["budget_limit_micro_usd"] == LIMIT and other["budget_limit_micro_usd"] == 500_000
    assert mine["settled_micro_usd"] == counters(pg, RETAIL_TENANT)["settled"]
    assert mine["available_micro_usd"] == LIMIT - mine["settled_micro_usd"]
    assert mine["period"] == f"{current_period(pg):%Y-%m}"


def test_usage_ignores_every_client_supplied_tenant_hint(gateway, insert_key):
    retail, _docs = insert_key(RETAIL_APP, RETAIL_TENANT), insert_key(DOCS_APP, DOCS_TENANT)
    resp = gateway.client.get(
        f"/v1/usage?tenant_id={DOCS_TENANT}&tenant={DOCS_TENANT}",
        headers={**auth(retail), "X-Tenant-Id": DOCS_TENANT, "X-Tenant": DOCS_TENANT},
    )
    assert resp.status_code == 200 and resp.json()["tenant_id"] == RETAIL_TENANT


def test_usage_for_a_period_without_a_ledger_record_is_empty(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.get("/v1/usage?period=2020-01", headers=auth(key))
    assert resp.status_code == 200
    assert resp.json() == {
        "tenant_id": RETAIL_TENANT,
        "period": "2020-01",
        "budget_limit_micro_usd": None,
        "reserved_micro_usd": 0,
        "settled_micro_usd": 0,
        "uncertain_micro_usd": 0,
        "available_micro_usd": None,
        "requests": {"reserved": 0, "settled": 0, "released": 0, "unknown": 0},
    }


@pytest.mark.parametrize(
    "period", ["2026-13", "2026-00", "2026-1", "26-11", "2026-11-01", "abc", "0000-01", ""]
)
def test_usage_rejects_a_bad_period_with_422(gateway, insert_key, period):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.get("/v1/usage", params={"period": period}, headers=auth(key))
    assert resp.status_code == 422
    assert period not in resp.text or period == ""  # the value is never echoed


def test_usage_without_a_key_is_the_standard_401(gateway):
    assert gateway.client.get("/v1/usage").status_code == 401
    assert gateway.client.get("/v1/usage?period=garbage").status_code == 401


def test_usage_fails_closed_when_the_ledger_is_down(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    gateway.app.state.ledger.pool = FaultPool(gateway.app.state.db.pool, fail_connections_from=1)
    resp = gateway.client.get("/v1/usage", headers=auth(key))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "ledger_unavailable"


# --------------------------------------------------------------------------- logs


def test_ledger_logs_never_carry_the_prompt_or_the_output(make_gateway, insert_key, log_stream):
    gateway = make_gateway(provider=FixedResultProvider(success(10**30, 10**30)))
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    secret = "SECRET-PROMPT-MARKER-77"
    gateway.client.post(URL, json={**BODY, "input": secret, "max_output_tokens": 1}, headers=auth(key))
    assert secret not in log_stream.getvalue() and "tok1" not in log_stream.getvalue()
    assert key.key not in log_stream.getvalue()
