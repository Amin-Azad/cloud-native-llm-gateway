"""Liveness and readiness endpoints (unversioned, no authentication)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness: the process is up. Never touches the database."""
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    """Readiness: config is loaded (guaranteed by startup) and the ledger database answers."""
    if await request.app.state.db.is_ready():
        return JSONResponse({"status": "ready"})
    return JSONResponse(
        {"status": "not_ready", "checks": {"database": "fail"}}, status_code=503
    )
