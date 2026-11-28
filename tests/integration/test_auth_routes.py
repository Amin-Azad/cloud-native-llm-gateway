"""POST /v1/generate authentication and authorization, on real PostgreSQL.

`gateway.spy` wraps the mock provider, so every rejection test can prove the provider was
NOT reached.
"""

from __future__ import annotations

import json

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from llm_gateway.api.v1 import unauthenticated_response
from llm_gateway.auth import generate_key
from llm_gateway.config import Settings
from llm_gateway.main import create_app
from tests.integration.conftest import (
    DOCS_APP,
    DOCS_TENANT,
    FAST_HASHER,
    RETAIL_APP,
    RETAIL_TENANT,
    SpyProvider,
)
from tests.integration.route_sweep import keyless_violations, v1_operations

URL = "/v1/generate"
GOOD_BODY = {"model": "mock-small", "input": "hello"}
JSON_CT = {"content-type": "application/json"}

# The one 401 every credential failure must produce, byte for byte.
UNAUTHENTICATED = unauthenticated_response()
UNAUTHENTICATED_BODY = UNAUTHENTICATED.body


def bearer(key) -> dict[str, str]:
    return {"Authorization": f"Bearer {key.key}"}


def assert_standard_401(resp) -> None:
    assert resp.status_code == 401
    assert resp.content == UNAUTHENTICATED_BODY
    assert resp.headers["www-authenticate"] == "Bearer"


# --------------------------------------------------------------------------- success


def test_valid_key_and_allowed_model_reaches_the_provider_once(gateway, insert_key, log_stream):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(URL, json=GOOD_BODY, headers=bearer(key))
    assert resp.status_code == 200
    assert [(c.model, c.input, c.max_output_tokens) for c in gateway.spy.calls] == [
        ("mock-small", "hello", 256)
    ]
    # The provider never sees the tenant; the orchestrator's log line shows whose key it was.
    events = [json.loads(line) for line in log_stream.getvalue().splitlines() if line.strip()]
    (call,) = [e for e in events if e["event"] == "provider_call"]
    assert (call["tenant_id"], call["app_id"]) == (RETAIL_TENANT, RETAIL_APP)


def test_max_output_tokens_defaults_to_256_and_is_bounded(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    gateway.client.post(URL, json=GOOD_BODY, headers=bearer(key))
    gateway.client.post(URL, json={**GOOD_BODY, "max_output_tokens": 32768}, headers=bearer(key))
    # 32768 is a valid request value; the effective cap is clamped to the tenant's 300.
    assert [c.max_output_tokens for c in gateway.spy.calls] == [256, 300]
    for bad in (0, -1, 32769, None, "5", 1.5):
        resp = gateway.client.post(
            URL, json={**GOOD_BODY, "max_output_tokens": bad}, headers=bearer(key)
        )
        assert resp.status_code == 422, bad
    assert len(gateway.spy.calls) == 2


# --------------------------------------------------------------------------- 401


def _failure_cases(gateway, insert_key):
    """(label, headers) for every kind of credential failure."""
    good = insert_key(RETAIL_APP, RETAIL_TENANT)
    revoked = insert_key(RETAIL_APP, RETAIL_TENANT, revoked=True)
    other = generate_key(FAST_HASHER)
    wrong_secret = f"Bearer lgw_{good.key_id}_{other.key[len(f'lgw_{other.key_id}_'):]}"
    return [
        ("missing", {}),
        ("not bearer", {"Authorization": "Basic dXNlcjpwYXNz"}),
        ("malformed", {"Authorization": "Bearer not-a-key"}),
        ("unknown key_id", bearer(generate_key(FAST_HASHER))),
        ("wrong secret", {"Authorization": wrong_secret}),
        ("revoked", bearer(revoked)),
    ]


def test_every_auth_failure_gives_the_same_401_and_never_reaches_the_handler(
    gateway, insert_key
):
    cases = _failure_cases(gateway, insert_key)
    assert len(cases) == 6
    for label, headers in cases:
        resp = gateway.client.post(URL, json=GOOD_BODY, headers=headers)
        assert_standard_401(resp)
        assert resp.json()["error"]["code"] == "unauthenticated", label
    assert gateway.spy.calls == []


@pytest.mark.parametrize(
    ("label", "kwargs"),
    [
        ("invalid json", {"content": b"{not json", "headers": JSON_CT}),
        ("empty body", {"content": b"", "headers": JSON_CT}),
        ("no body, no content type", {}),
        ("wrong content type", {"content": b"hello", "headers": {"content-type": "text/plain"}}),
        ("unknown field", {"json": {**GOOD_BODY, "tenant_id": "demo-docs"}}),
        ("invalid model type", {"json": {"model": 5, "input": "x"}}),
    ],
)
def test_without_a_key_every_body_gets_401_never_422(gateway, label, kwargs):
    resp = gateway.client.post(URL, **kwargs)
    assert_standard_401(resp)
    assert gateway.spy.calls == []


def test_with_a_key_invalid_json_and_wrong_content_type_get_422(gateway, insert_key):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    for kwargs in (
        {"content": b"{not json", "headers": JSON_CT},
        {"content": b"", "headers": JSON_CT},
        {"content": b"hello", "headers": {"content-type": "text/plain"}},
    ):
        headers = {**kwargs.get("headers", {}), **bearer(key)}
        resp = gateway.client.post(URL, content=kwargs["content"], headers=headers)
        assert resp.status_code == 422
        assert resp.json() == {
            "error": {"code": "validation_error", "message": "Request validation failed."}
        }
    assert gateway.spy.calls == []


def test_every_v1_route_rejects_a_keyless_request_with_the_standard_401(gateway):
    """Fails CI if a future /v1 route forgets to authenticate first (see route_sweep.py)."""
    assert ("POST", "/v1/generate") in v1_operations(gateway.app), "sweep would be vacuous"
    assert keyless_violations(gateway.app, gateway.client, UNAUTHENTICATED_BODY) == []
    assert gateway.spy.calls == []


def test_the_sweep_flags_a_v1_route_that_forgets_to_authenticate(repo_config_dir):
    """Proves the sweep can fail: a fresh app with two deliberately broken routes."""
    app = create_app(
        Settings(
            _env_file=None,
            database_url="postgresql://u:pw@127.0.0.1:1/none",  # never reached: no key, no lookup
            config_dir=repo_config_dir,
        )
    )
    leaky = APIRouter(prefix="/v1")

    @leaky.get("/leaky")  # never authenticates
    async def leaky_route() -> dict:
        return {"ok": True}

    @leaky.post("/body-first")  # FastAPI parses the body first, so a keyless call gets 422
    async def body_first_route(payload: dict) -> dict:
        return payload

    app.include_router(leaky)

    with TestClient(app) as client:
        violations = keyless_violations(app, client, UNAUTHENTICATED_BODY)

    assert violations == ["GET /v1/leaky -> 200", "POST /v1/body-first -> 422"]


def test_a_key_whose_application_moved_to_another_tenant_is_rejected(
    gateway, insert_key, migrator_conn
):
    key = insert_key(DOCS_APP, DOCS_TENANT)
    # The row says the key belongs to demo-retail while config places the app in demo-docs.
    migrator_conn.execute(
        "UPDATE llm_gateway.api_keys SET tenant_id = %s WHERE key_id = %s",
        (RETAIL_TENANT, key.key_id),
    )
    migrator_conn.commit()
    assert_standard_401(gateway.client.post(URL, json=GOOD_BODY, headers=bearer(key)))
    assert gateway.spy.calls == []


def test_database_outage_during_lookup_fails_closed_with_503(repo_config_dir):
    settings = Settings(
        _env_file=None,
        database_url="postgresql://u:pw@127.0.0.1:1/none",  # nothing listens on port 1
        config_dir=repo_config_dir,
        db_connect_timeout_seconds=1,
        db_pool_timeout_seconds=0.5,
    )
    spy = SpyProvider()
    app = create_app(settings, providers={"mock": spy})
    with TestClient(app) as client:
        resp = client.post(URL, json=GOOD_BODY, headers=bearer(generate_key(FAST_HASHER)))
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "ledger_unavailable"
    assert spy.calls == []


# --------------------------------------------------------------------------- tenant


def test_tenant_id_in_the_body_is_rejected_not_ignored(gateway, insert_key):
    key = insert_key(DOCS_APP, DOCS_TENANT)
    resp = gateway.client.post(
        URL, json={**GOOD_BODY, "tenant_id": RETAIL_TENANT}, headers=bearer(key)
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"
    assert b"tenant_id" not in resp.content  # nothing client-supplied is echoed
    assert gateway.spy.calls == []


def test_tenant_hints_in_header_or_query_do_not_change_the_tenant(
    gateway, insert_key, log_stream
):
    key = insert_key(DOCS_APP, DOCS_TENANT)
    hints = {"X-Tenant-Id": RETAIL_TENANT, "X-Tenant": RETAIL_TENANT}
    url = f"{URL}?tenant_id={RETAIL_TENANT}"

    # demo-retail may use mock-large, demo-docs may not: if the hints won, this would be 200.
    resp = gateway.client.post(
        url, json={"model": "mock-large", "input": "x"}, headers={**bearer(key), **hints}
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "model_not_allowed"
    assert gateway.spy.calls == []

    # Positive case: a model demo-docs does allow still works, and the provider is called once.
    resp = gateway.client.post(url, json=GOOD_BODY, headers={**bearer(key), **hints})
    assert resp.status_code == 200
    assert len(gateway.spy.calls) == 1
    # The provider never sees the tenant; the orchestrator's log line shows whose key it was.
    events = [json.loads(line) for line in log_stream.getvalue().splitlines() if line.strip()]
    (call,) = [e for e in events if e["event"] == "provider_call"]
    assert call["tenant_id"] == DOCS_TENANT


# --------------------------------------------------------------------------- 403


def test_model_not_in_the_tenants_allowlist_is_403_before_the_handler(gateway, insert_key):
    # demo-docs allows only mock-small; mock-large exists in models.yaml but is not allowed.
    docs_key = insert_key(DOCS_APP, DOCS_TENANT)
    responses = [
        gateway.client.post(
            URL, json={"model": model, "input": "x"}, headers=bearer(docs_key)
        )
        for model in ("mock-large", "no-such-model", "GPT-4 Turbo!", "mock-small ")
    ]
    for resp in responses:
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "model_not_allowed"
    # Known-but-not-allowed and unknown models cannot be told apart.
    assert len({r.content for r in responses}) == 1
    assert gateway.spy.calls == []


def test_the_same_model_is_allowed_for_a_tenant_that_lists_it(gateway, insert_key):
    retail_key = insert_key(RETAIL_APP, RETAIL_TENANT)
    resp = gateway.client.post(
        URL, json={"model": "mock-large", "input": "x"}, headers=bearer(retail_key)
    )
    assert resp.status_code == 200
    assert len(gateway.spy.calls) == 1


def test_authentication_is_checked_before_the_allowlist(gateway):
    resp = gateway.client.post(URL, json={"model": "no-such-model", "input": "x"})
    assert_standard_401(resp)


# --------------------------------------------------------------------------- docs


def test_openapi_still_documents_the_generate_request_body(gateway):
    schema = gateway.client.get("/openapi.json").json()
    body = schema["paths"]["/v1/generate"]["post"]["requestBody"]["content"]["application/json"]
    assert set(body["schema"]["properties"]) == {"model", "input", "max_output_tokens"}
    assert body["schema"]["additionalProperties"] is False
