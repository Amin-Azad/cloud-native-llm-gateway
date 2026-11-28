"""The one error-body format for the API: {"error": {"code": ..., "message": ...}}.

Messages are fixed text. They never echo client input (field names, values, headers).
"""

from __future__ import annotations

from fastapi.responses import JSONResponse


def error_response(
    status: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
    extra: dict[str, object] | None = None,
) -> JSONResponse:
    """`extra` adds top-level fields next to `error` (the generate fields of an error that
    has a ledger record, docs/api/v1.md)."""
    body: dict[str, object] = {"error": {"code": code, "message": message}}
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=status, headers=headers)
