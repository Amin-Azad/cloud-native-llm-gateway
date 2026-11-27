"""Logging never carries prompt/output text, credentials, exception messages or tracebacks."""

from __future__ import annotations

import io
import json
import logging

import pytest
import structlog
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from llm_gateway.config import Settings
from llm_gateway.log import REDACTED, configure_logging
from llm_gateway.main import create_app

SECRET = "TOP-SECRET-MARKER-7f3a"


@pytest.fixture
def log_stream() -> io.StringIO:
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    yield stream
    logging.getLogger().handlers.clear()


def _lines(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_output_is_one_json_object_per_line(log_stream):
    structlog.get_logger("t").info("hello", count=3)
    (line,) = _lines(log_stream)
    assert line["event"] == "hello"
    assert line["count"] == 3
    assert line["level"] == "info"
    assert "timestamp" in line


@pytest.mark.parametrize(
    "key",
    ["input", "output", "prompt", "authorization", "Authorization", "x-api-key", "cookie",
     "set-cookie", "password", "database_url"],
)
def test_sensitive_keys_are_redacted(log_stream, key):
    structlog.get_logger("t").info("evt", **{key: SECRET})
    out = log_stream.getvalue()
    assert SECRET not in out
    assert _lines(log_stream)[0][key] == REDACTED


def test_nested_sensitive_keys_are_redacted(log_stream):
    structlog.get_logger("t").info("evt", headers={"cookie": SECRET, "accept": "json"})
    line = _lines(log_stream)[0]
    assert SECRET not in log_stream.getvalue()
    assert line["headers"] == {"cookie": REDACTED, "accept": "json"}


@pytest.mark.parametrize(
    "message",
    [
        f"connect postgresql://llm_gateway_app:{SECRET}@db:5432/llm_gateway failed",
        f"host=db user=app password={SECRET} dbname=x",
        f"header Authorization: Bearer {SECRET}",
        f"key lgw_abc123_{SECRET}",
    ],
)
def test_credentials_are_scrubbed_from_stdlib_messages(log_stream, message):
    logging.getLogger("psycopg.pool").warning(message)
    assert SECRET not in log_stream.getvalue()
    assert REDACTED in log_stream.getvalue()


def test_stdlib_exception_keeps_type_only(log_stream):
    """Covers the tuple exc_info path used by stdlib, uvicorn and psycopg records."""
    try:
        raise ValueError(f"bad value {SECRET}")
    except ValueError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    out = log_stream.getvalue()
    (line,) = _lines(log_stream)
    assert line["error_type"] == "ValueError"
    assert SECRET not in out
    assert "Traceback" not in out
    assert "exception" not in line and "exc_info" not in line


def test_stdlib_explicit_exc_info_tuple_keeps_type_only(log_stream):
    try:
        raise KeyError(SECRET)
    except KeyError as exc:
        info = (type(exc), exc, exc.__traceback__)
    logging.getLogger("psycopg").error("failed", exc_info=info)  # logged outside the except
    out = log_stream.getvalue()
    assert _lines(log_stream)[0]["error_type"] == "KeyError"
    assert SECRET not in out
    assert "Traceback" not in out


def test_structlog_exception_keeps_type_only(log_stream):
    try:
        raise RuntimeError(SECRET)
    except RuntimeError:
        structlog.get_logger("t").exception("boom")
    out = log_stream.getvalue()
    assert _lines(log_stream)[0]["error_type"] == "RuntimeError"
    assert SECRET not in out
    assert "Traceback" not in out


def test_plain_log_inside_except_gets_no_error_type(log_stream):
    try:
        raise RuntimeError("unrelated")
    except RuntimeError:
        structlog.get_logger("t").info("normal event")
    assert "error_type" not in _lines(log_stream)[0]


# --------------------------------------------------------------------------- HTTP layer


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str


@pytest.fixture
def client(log_stream, repo_config_dir):
    settings = Settings(
        _env_file=None,
        database_url=f"postgresql://u:{SECRET}@127.0.0.1:1/none",
        config_dir=repo_config_dir,
        db_pool_min_size=0,
    )
    app = create_app(settings)

    @app.post("/_test/echo")
    async def echo(body: _Body) -> dict:
        return {"ok": True}

    @app.get("/_test/crash")
    async def crash() -> dict:
        raise RuntimeError(f"crash with {SECRET}")

    @app.get("/_test/item/{item_id}")
    async def item(item_id: str) -> dict:
        return {"ok": True}

    @app.get("/_test/crash/{marker}")
    async def crash_with_path(marker: str) -> dict:
        raise RuntimeError("boom")

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def test_request_body_and_auth_header_are_not_logged_or_echoed(client, log_stream):
    resp = client.post(
        "/_test/echo",
        json={"model": "m", "input": SECRET, "tenant_id": SECRET},
        headers={"Authorization": f"Bearer {SECRET}", "Cookie": f"s={SECRET}"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"
    assert SECRET not in resp.text
    assert SECRET not in log_stream.getvalue()
    assert any(line.get("event") == "http_request" for line in _lines(log_stream))


def _http_lines(stream: io.StringIO) -> list[dict]:
    return [l for l in _lines(stream) if l.get("event") in ("http_request", "unhandled_error")]


def _without_test_client_logs(stream: io.StringIO) -> str:
    """All log output except lines from the httpx test client, which logs the full request
    URL into this stream. Every other logger (gateway, uvicorn, psycopg...) stays checked."""
    return "\n".join(json.dumps(l) for l in _lines(stream) if l.get("logger") != "httpx")


def test_matched_route_logs_template_not_raw_path(client, log_stream):
    resp = client.get(f"/_test/item/{SECRET}")
    assert resp.status_code == 200
    assert SECRET not in _without_test_client_logs(log_stream)
    (line,) = _http_lines(log_stream)
    assert line["route"] == "/_test/item/{item_id}"
    assert line["method"] == "GET"
    assert line["status"] == 200
    assert isinstance(line["duration_ms"], float)
    assert "path" not in line


def test_unmatched_route_logs_placeholder(client, log_stream):
    resp = client.get(f"/no/such/{SECRET}?q={SECRET}")
    assert resp.status_code == 404
    assert SECRET not in _without_test_client_logs(log_stream)
    (line,) = _http_lines(log_stream)
    assert line["route"] == "(unmatched)"
    assert line["status"] == 404


def test_crash_on_matched_route_logs_template_not_raw_path(client, log_stream):
    resp = client.get(f"/_test/crash/{SECRET}")
    assert resp.status_code == 500
    assert SECRET not in _without_test_client_logs(log_stream)
    lines = _http_lines(log_stream)
    assert {l["event"] for l in lines} == {"unhandled_error", "http_request"}
    assert all(l["route"] == "/_test/crash/{marker}" for l in lines)


def test_nonstandard_method_is_logged_as_other(client, log_stream):
    client.request(f"M{SECRET.replace('-', '')}", "/_test/item/x")
    assert SECRET.replace("-", "") not in _without_test_client_logs(log_stream)
    (line,) = _http_lines(log_stream)
    assert line["method"] == "OTHER"


def test_validation_error_is_generic_and_echoes_nothing(client, log_stream):
    resp = client.post(
        "/_test/echo",
        json={"model": SECRET, f"field_{SECRET}": SECRET, "tenant_id": SECRET},
    )
    assert resp.status_code == 422
    assert resp.json() == {
        "error": {"code": "validation_error", "message": "Request validation failed."}
    }
    assert SECRET not in resp.text
    assert SECRET not in log_stream.getvalue()


def test_validation_error_with_secret_only_in_field_name(client, log_stream):
    resp = client.post("/_test/echo", json={"model": "ok", SECRET: 1})
    assert resp.status_code == 422
    assert SECRET not in resp.text
    assert SECRET not in log_stream.getvalue()


def test_validation_error_with_secret_in_wrong_typed_value(client, log_stream):
    resp = client.post("/_test/echo", json={"model": {"x": SECRET}})
    assert resp.status_code == 422
    assert SECRET not in resp.text
    assert SECRET not in log_stream.getvalue()


def test_unhandled_error_returns_generic_500_and_logs_type_only(client, log_stream):
    resp = client.get("/_test/crash")
    assert resp.status_code == 500
    assert resp.json() == {
        "error": {"code": "internal_error", "message": "Unexpected gateway error"}
    }
    out = log_stream.getvalue()
    assert SECRET not in out
    assert "Traceback" not in out
    assert any(line.get("error_type") == "RuntimeError" for line in _lines(log_stream))
