"""Idempotency through POST /v1/generate on real PostgreSQL (ADR 0002, docs/api/v1.md).

Every test that uses a gateway is also checked, at teardown, against the accounting invariant
(tests/integration/conftest.py). The two-process and HTTP-process tests are in
test_idempotency_processes.py.
"""

from __future__ import annotations

import pytest

from llm_gateway.idempotency import payload_hash
from llm_gateway.providers import Outcome, ProviderResult
from tests.integration.conftest import (
    DOCS_APP,
    DOCS_TENANT,
    RETAIL_APP,
    RETAIL_TENANT,
    FixedResultProvider,
)
from tests.integration.ledger_support import (
    FaultPool,
    all_requests,
    counters,
    current_period,
    fetch_rows,
    previous_period,
    request_row,
    seed_keyed_request,
)
from tests.integration.test_ledger_flow import LIMIT, Sequence, success

URL = "/v1/generate"
INPUT = "Summarise this."
BODY = {"model": "mock-small", "input": INPUT}
HASH = payload_hash("mock-small", INPUT, 256)  # BODY, with the default applied
KEY = "retry-key-0001"
FIXED_422 = "Request validation failed."
LEDGER_FIELDS = {"request_id", "outcome", "cost", "replayed", "created_at", "model"}


def headers(key, idem=KEY, **extra):
    h = {"Authorization": f"Bearer {key.key}", **extra}
    if idem is not None:
        h["Idempotency-Key"] = idem
    return h


def post(gateway, key, body=BODY, idem=KEY, **extra):
    return gateway.client.post(URL, json=body, headers=headers(key, idem, **extra))


# --------------------------------------------------------------------------- replay by state


@pytest.mark.parametrize(
    ("behavior", "status", "state", "outcome", "code"),
    [
        ("success", 200, "settled", "succeeded", None),
        ("fail", 502, "released", "failed", "provider_error"),
        ("unknown", 504, "unknown", "unknown", "outcome_unknown"),
    ],
)
def test_the_same_key_and_payload_replays_the_stored_record_without_a_second_call(
    make_gateway, insert_key, pg, behavior, status, state, outcome, code
):
    gateway = make_gateway(behavior)
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    first = post(gateway, key)
    assert first.status_code == status and first.json()["replayed"] is False
    before = counters(pg, RETAIL_TENANT)

    again = post(gateway, key)
    body = again.json()
    assert again.status_code == status  # mirrors the original outcome
    assert body.get("error", {}).get("code") == code
    assert body["replayed"] is True and body["outcome"] == outcome
    assert body["request_id"] == first.json()["request_id"]
    assert body["created_at"] == first.json()["created_at"]
    assert body["max_output_tokens"] == first.json()["max_output_tokens"]
    assert body["output"] is None and body["usage"] is None
    assert body["cost"] == first.json()["cost"] and body["cost"]["state"] == state
    assert len(gateway.spy.calls) == 1  # no second provider call
    assert len(all_requests(pg)) == 1  # no new row
    assert counters(pg, RETAIL_TENANT) == before  # nothing reserved, nothing settled again
    row = request_row(pg, body["request_id"])
    assert row["idempotency_key"] == KEY and row["payload_hash"] == HASH


def test_an_omitted_max_output_tokens_is_the_same_request_as_an_explicit_256(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    assert post(gateway, key).status_code == 200
    again = post(gateway, key, {**BODY, "max_output_tokens": 256})
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert len(gateway.spy.calls) == 1


def test_the_requested_cap_not_the_effective_one_is_the_identity(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    # demo-retail's limit is 300: 300 and 400 both run with an effective cap of 300.
    assert post(gateway, key, {**BODY, "max_output_tokens": 300}).status_code == 200
    again = post(gateway, key, {**BODY, "max_output_tokens": 400})
    assert again.status_code == 409 and again.json()["error"]["code"] == "idempotency_key_reused"
    assert len(gateway.spy.calls) == 1


def test_a_request_without_a_key_has_no_duplicate_protection(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    a, b = post(gateway, key, idem=None), post(gateway, key, idem=None)
    assert a.status_code == b.status_code == 200
    assert a.json()["request_id"] != b.json()["request_id"] and b.json()["replayed"] is False
    assert len(gateway.spy.calls) == 2 and len(all_requests(pg)) == 2
    assert {r["idempotency_key"] for r in all_requests(pg)} == {None}


def test_the_key_is_scoped_to_the_tenant_and_shared_by_its_keys(gateway, insert_key, pg):
    retail_a, retail_b = insert_key(RETAIL_APP, RETAIL_TENANT), insert_key(RETAIL_APP, RETAIL_TENANT)
    docs = insert_key(DOCS_APP, DOCS_TENANT)
    first = post(gateway, retail_a)
    other_tenant = post(gateway, docs)  # same key text, another tenant: an independent request
    assert other_tenant.status_code == 200 and other_tenant.json()["replayed"] is False
    assert other_tenant.json()["request_id"] != first.json()["request_id"]
    same_tenant = post(gateway, retail_b)  # another credential of the same tenant: shared namespace
    assert same_tenant.json()["replayed"] is True
    assert same_tenant.json()["request_id"] == first.json()["request_id"]
    assert len(gateway.spy.calls) == 2 and len(all_requests(pg)) == 2


# --------------------------------------------------------------------------- 409s


def test_a_row_still_reserved_is_409_request_in_progress_with_the_ledger_fields(
    gateway, insert_key, pg
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    rid = seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg), idem_key=KEY, payload_hash=HASH
    )
    resp = post(gateway, key)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "request_in_progress"
    body = resp.json()
    assert body["request_id"] == rid and body["outcome"] == "in_progress"
    assert body["replayed"] is True and body["output"] is None and body["usage"] is None
    assert body["cost"]["state"] == "reserved" and body["cost"]["estimated_micro_usd"] == 1000
    assert (body["cost"]["settled_micro_usd"], body["cost"]["uncertain_micro_usd"]) == (0, 0)
    assert gateway.spy.calls == [] and len(all_requests(pg)) == 1


@pytest.mark.parametrize("state", ["reserved", "settled", "released", "unknown"])
@pytest.mark.parametrize(
    "different",
    [
        {"model": "mock-large"},
        {"input": "A different input."},
        {"max_output_tokens": 100},
    ],
    ids=["model", "input", "max_output_tokens"],
)
def test_a_different_payload_is_409_idempotency_key_reused_in_every_state(
    gateway, insert_key, pg, state, different
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key=KEY, payload_hash=HASH, state=state,
    )  # fmt: skip
    resp = post(gateway, key, {**BODY, **different})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "idempotency_key_reused"
    assert set(resp.json()) == {"error"}  # no ledger fields, no other request's id
    assert gateway.spy.calls == [] and len(all_requests(pg)) == 1


# --------------------------------------------------------------------------- the header


@pytest.mark.parametrize(
    "value",
    [b"", b"k" * 129, b"has space", b" lead", b"tab\there", b"del\x7f", "héllo".encode(), b"\xff\xfe"],
    ids=["empty", "129 chars", "space", "leading space", "tab", "DEL", "non-ASCII", "invalid UTF-8"],
)
def test_an_invalid_header_is_422_with_a_fixed_message_and_no_echo(
    gateway, insert_key, pg, log_stream, value
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(
        URL, json=BODY, headers=[(b"authorization", f"Bearer {key.key}".encode()),
                                 (b"idempotency-key", value)]  # fmt: skip
    )
    assert resp.status_code == 422
    assert resp.json() == {"error": {"code": "validation_error", "message": FIXED_422}}
    if value.isascii() and len(value) > 3:
        assert value.decode() not in resp.text + log_stream.getvalue()
    assert gateway.spy.calls == [] and all_requests(pg) == []


def test_a_repeated_header_is_422(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(
        URL, json=BODY, headers=[("authorization", f"Bearer {key.key}"),
                                 ("idempotency-key", "a"), ("idempotency-key", "b")]  # fmt: skip
    )
    assert resp.status_code == 422 and resp.json()["error"]["message"] == FIXED_422
    assert gateway.spy.calls == []


def test_a_128_character_key_is_accepted(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    assert post(gateway, key, idem="k" * 128).status_code == 200


def test_authentication_comes_before_header_validation(gateway):
    resp = gateway.client.post(URL, json=BODY, headers={"Idempotency-Key": "bad key"})
    assert resp.status_code == 401


# --------------------------------------------------------------------------- rejected requests


@pytest.mark.parametrize(
    "rejected",
    [
        {"json": {**BODY, "model": "nope"}},  # 403
        {"json": {**BODY, "input": "x" * 4001}},  # 413
        {"json": {**BODY, "tenant_id": "x"}},  # 422
    ],
    ids=["403", "413", "422"],
)
def test_a_request_rejected_before_any_reservation_stores_nothing_so_its_key_is_reusable(
    gateway, insert_key, pg, rejected
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, headers=headers(key), **rejected)
    assert resp.status_code in (403, 413, 422) and all_requests(pg) == []
    ok = post(gateway, key)
    assert ok.status_code == 200 and ok.json()["replayed"] is False
    assert len(gateway.spy.calls) == 1


def test_a_402_stores_nothing_so_the_key_is_reusable(gateway, insert_key, pg):
    # The seed moves the counters exactly as a real settled request would, so the counter
    # invariant stays enabled (teardown proves the 402 left no counter behind).
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_keyed_request(  # fills the budget with an unrelated request
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key="other", payload_hash=HASH, state="settled", settled=LIMIT,
    )  # fmt: skip
    assert post(gateway, key).status_code == 402
    assert [r["idempotency_key"] for r in all_requests(pg)] == ["other"]  # no row for KEY


def test_a_503_whose_commit_was_rolled_back_leaves_the_key_usable(make_gateway, insert_key, pg):
    gateway = make_gateway()
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    gateway.app.state.ledger.pool = FaultPool(
        gateway.app.state.db.pool, commit_modes={1: "rollback_then_raise"}
    )
    assert post(gateway, key).status_code == 503 and all_requests(pg) == []
    ok = post(gateway, key)
    assert ok.status_code == 200 and ok.json()["replayed"] is False
    assert len(gateway.spy.calls) == 1


def test_an_ambiguous_reserve_commit_makes_a_same_key_retry_409_never_a_second_call(
    make_gateway, insert_key, pg
):
    gateway = make_gateway()
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    gateway.app.state.ledger.pool = FaultPool(
        gateway.app.state.db.pool, commit_modes={1: "commit_then_raise"}
    )
    first = post(gateway, key)  # the reservation IS committed, the gateway cannot know
    assert first.status_code == 503 and first.json()["error"]["code"] == "ledger_unavailable"
    assert gateway.spy.calls == []
    (row,) = all_requests(pg)
    assert row["state"] == "reserved" and row["idempotency_key"] == KEY

    retry = post(gateway, key)
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "request_in_progress"
    assert retry.json()["request_id"] == str(row["id"]) and retry.json()["replayed"] is True
    assert gateway.spy.calls == []  # still never called
    assert counters(pg, RETAIL_TENANT)["reserved"] == row["estimated_micro_usd"]
    assert len(all_requests(pg)) == 1


def test_an_unconfirmed_settlement_makes_a_same_key_retry_409_never_a_second_call(
    make_gateway, insert_key, pg
):
    gateway = make_gateway()
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    real_pool = gateway.app.state.ledger.pool
    # Commit 1 (reserve) works; every settle attempt (commits 2-4) is rolled back.
    gateway.app.state.ledger.pool = FaultPool(real_pool, always=(2, "rollback_then_raise"))
    first = post(gateway, key)
    assert first.status_code == 200 and first.json()["cost"]["state"] == "unconfirmed"
    assert first.json()["output"] is not None
    gateway.app.state.ledger.pool = real_pool  # the database is back

    retry = post(gateway, key)
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "request_in_progress"
    assert retry.json()["request_id"] == first.json()["request_id"]
    assert retry.json()["cost"]["state"] == "reserved"  # what the database shows
    assert len(gateway.spy.calls) == 1
    (row,) = all_requests(pg)
    assert row["state"] == "reserved"
    assert counters(pg, RETAIL_TENANT)["reserved"] == row["estimated_micro_usd"]


# --------------------------------------------------------------------------- precedence


def _set_period(pg, tenant, **columns):
    import psycopg

    sets = ", ".join(f"{c} = %s" for c in columns)
    with psycopg.connect(pg.migration, connect_timeout=5) as conn:
        conn.execute(
            f"UPDATE llm_gateway.budget_periods SET {sets} WHERE tenant_id = %s", (*columns.values(), tenant)
        )


def test_a_replay_is_not_pre_empted_by_an_exhausted_budget(gateway, insert_key, pg):
    gateway.check_invariants = False  # counters are edited by hand below
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    first = post(gateway, key)
    assert first.status_code == 200
    _set_period(pg, RETAIL_TENANT, settled_micro_usd=LIMIT)  # nothing fits any more

    replay = post(gateway, key)
    assert replay.status_code == 200 and replay.json()["replayed"] is True  # not 402
    assert replay.json()["request_id"] == first.json()["request_id"]
    assert post(gateway, key, idem="a-new-key").status_code == 402  # control: new keys do see it
    assert len(gateway.spy.calls) == 1


def test_a_replay_is_not_pre_empted_by_a_budget_config_mismatch(gateway, insert_key, pg):
    gateway.check_invariants = False
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    first = post(gateway, key)
    _set_period(pg, RETAIL_TENANT, budget_limit_micro_usd=LIMIT + 1)  # stored != configured

    replay = post(gateway, key)
    assert replay.status_code == 200 and replay.json()["request_id"] == first.json()["request_id"]
    different = post(gateway, key, {**BODY, "input": "other"})
    assert different.status_code == 409 and different.json()["error"]["code"] == "idempotency_key_reused"
    control = post(gateway, key, idem="a-new-key")
    assert control.status_code == 503 and control.json()["error"]["code"] == "budget_config_mismatch"
    assert len(gateway.spy.calls) == 1


def test_a_replay_is_not_pre_empted_by_unaccounted_over_bound_spend(make_gateway, insert_key, pg):
    provider = Sequence(
        ProviderResult(Outcome.SUCCESS, "tok1", 3, 5),
        ProviderResult(Outcome.SUCCESS, "tok1", 10**30, 10**30),  # unrepresentable: fails closed
    )
    gateway = make_gateway(provider=provider)
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    good = post(gateway, key, idem="good-key")
    bad = post(gateway, key, idem="bad-key", body={**BODY, "max_output_tokens": 1})
    assert good.status_code == 200 and bad.status_code == 504
    assert post(gateway, key, idem="new-key").status_code == 402  # the tenant is blocked...
    assert post(gateway, key, idem="good-key").json()["replayed"] is True  # ...replays are not
    again = post(gateway, key, idem="bad-key", body={**BODY, "max_output_tokens": 1})
    assert again.status_code == 504 and again.json()["replayed"] is True
    assert len(provider.calls) == 2


def test_a_replay_from_an_earlier_month_returns_the_original_row_and_reserves_nothing(
    gateway, insert_key, pg
):
    gateway.check_invariants = True
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    old = previous_period(pg)
    rid = seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, old, idem_key=KEY, payload_hash=HASH, state="settled"
    )
    # Even with this month's budget completely used up.
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key="filler", payload_hash=HASH, state="settled", settled=LIMIT,
    )  # fmt: skip
    replay = post(gateway, key)
    body = replay.json()
    assert replay.status_code == 200 and body["replayed"] is True and body["request_id"] == rid
    assert body["cost"]["budget_period"] == f"{old:%Y-%m}"  # the original period, not this month's
    assert body["cost"]["settled_micro_usd"] == 400
    assert gateway.spy.calls == []
    assert [str(r["id"]) for r in all_requests(pg) if r["idempotency_key"] == KEY] == [rid]
    assert counters(pg, RETAIL_TENANT, old)["settled"] == 400  # untouched


def test_a_replay_in_a_month_with_no_period_row_creates_none(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    old = previous_period(pg)
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, old, idem_key=KEY, payload_hash=HASH, state="settled"
    )
    assert post(gateway, key).json()["replayed"] is True
    periods = fetch_rows(pg, "SELECT period_start FROM llm_gateway.budget_periods")
    assert periods == [(old,)]  # this month's row was rolled back with the replay


def test_a_replay_reports_the_stored_pricing_version_not_the_current_one(gateway, insert_key, pg):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key=KEY, payload_hash=HASH, state="settled", pricing_version="old-2025-01",
    )  # fmt: skip
    assert post(gateway, key).json()["cost"]["pricing_version"] == "old-2025-01"


def test_the_allowlist_runs_before_the_key_lookup(gateway, insert_key, pg):
    # Validation and allowlist checks always run first (docs/api/v1.md): a request that reuses
    # a billed key with a model the tenant may not use gets 403, not a replay or a 409. (It
    # sends a different model, so it pins the check order, not a config change.)
    key = insert_key(DOCS_APP, DOCS_TENANT)  # demo-docs allows only mock-small
    first = post(gateway, key, {**BODY, "model": "mock-small"})
    assert first.status_code == 200
    again = post(gateway, key, {**BODY, "model": "mock-large"})
    assert again.status_code == 403
    assert post(gateway, key).json()["replayed"] is True


# --------------------------------------------------------------------------- logs


def test_the_key_and_the_hash_never_appear_in_any_log_record(make_gateway, insert_key, pg, log_stream):
    gateway = make_gateway(provider=FixedResultProvider(success(5, 5)))
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    secret = "IDEM-KEY-LEAK-MARKER-9c41b7"
    other_hash = payload_hash("mock-small", "another input", 256)
    # new -> replay -> reused -> in progress
    assert post(gateway, key, idem=secret).status_code == 200
    assert post(gateway, key, idem=secret).json()["replayed"] is True
    assert post(gateway, key, {**BODY, "input": "another input"}, idem=secret).status_code == 409
    seed_keyed_request(
        pg, key, RETAIL_TENANT, RETAIL_APP, current_period(pg),
        idem_key=secret + "-2", payload_hash=HASH,
    )  # fmt: skip
    assert post(gateway, key, idem=secret + "-2").status_code == 409
    # an invalid value on the way in
    post(gateway, key, idem="bad " + secret)
    text = log_stream.getvalue()
    assert text  # the paths above did log something
    for needle in (secret, HASH, other_hash, INPUT, "another input", key.key):
        assert needle not in text
