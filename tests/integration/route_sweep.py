"""Shared logic for the "every /v1 route requires a key" sweep.

Routes are discovered from the public OpenAPI schema: in this FastAPI version,
include_router() adds opaque wrapper objects to app.routes, so walking it would need private
attributes. Limitation (ADR 0003): a route declared with include_in_schema=False is not swept.
"""

from __future__ import annotations

import re

_METHODS = {"get", "post", "put", "patch", "delete"}


def v1_operations(app) -> list[tuple[str, str]]:
    """(METHOD, path) for every /v1 operation in the app's OpenAPI schema. Path parameters
    are filled with a dummy value so the path can be requested."""
    return [
        (method.upper(), re.sub(r"\{[^}]+\}", "x", path))
        for path, item in app.openapi()["paths"].items()
        if path.startswith("/v1")
        for method in item
        if method in _METHODS
    ]


def keyless_violations(app, client, expected_401_body: bytes) -> list[str]:
    """Send every /v1 operation a request with no key. Return a description of each one that
    did not answer with the byte-identical standard 401 (an empty list means all did)."""
    violations = []
    for method, path in v1_operations(app):
        resp = client.request(method, path)
        if resp.status_code != 401 or resp.content != expected_401_body:
            violations.append(f"{method} {path} -> {resp.status_code}")
    return violations
