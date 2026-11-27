"""The one error-body format for the API: {"error": {"code": ..., "message": ...}}.

Messages are fixed text. They never echo client input (field names, values, headers).
"""

from __future__ import annotations

from fastapi.responses import JSONResponse


def error_response(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )
