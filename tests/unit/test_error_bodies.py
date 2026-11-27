"""One error format, one source. log.py cannot import the helper (it builds its 500 at the
ASGI level, with raw bytes), so this test keeps the two from drifting apart."""

from __future__ import annotations

import asyncio

from llm_gateway.api.errors import error_response
from llm_gateway.log import RequestLogMiddleware


def test_hard_coded_500_body_in_log_py_equals_error_response():
    async def crash(_scope, _receive, _send):
        raise RuntimeError("boom")

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "method": "GET", "path": "/x", "headers": []}
    asyncio.run(RequestLogMiddleware(crash)(scope, receive, send))

    start = next(m for m in sent if m["type"] == "http.response.start")
    body = next(m for m in sent if m["type"] == "http.response.body")["body"]
    expected = error_response(500, "internal_error", "Unexpected gateway error")

    assert start["status"] == expected.status_code == 500
    assert body == expected.body
    assert (b"content-type", expected.headers["content-type"].encode()) in start["headers"]
