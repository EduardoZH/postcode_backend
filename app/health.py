"""
app/health.py — Health and readiness endpoints.

GET /health/live  → 200 {"status": "ok"}           (always, liveness)
GET /health/ready → 200 {"status": "ready"}         (after startup complete)
                  → 503 ErrorEnvelope               (before startup complete)

The middleware attaches request_id to request.state; we pass it into the 503 body.
Uses the shared _response() builder so the operational log records X-Error-Code.
A single DB-connection/revision hook point is left for B02.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.db import check_database
from app.errors import _response as error_response
from app.state import AppState, get_app_state

router = APIRouter(tags=["health"])

StateDep = Annotated[AppState, Depends(get_app_state)]


@router.get("/health/live")
async def liveness() -> JSONResponse:
    """Liveness probe — always 200 regardless of readiness state."""
    return JSONResponse({"status": "ok"})


@router.get("/health/ready")
async def readiness(request: Request, state: StateDep) -> JSONResponse:
    """
    Readiness probe.

    Returns 200 when the application has completed startup.
    Returns 503 (ErrorEnvelope) while startup is in progress; liveness still 200.

    Uses the shared error_response builder so the operational log records the error_code
    via the X-Error-Code header set by _response().

    B02 will add a DB-connection check here.
    """
    database_ready = False
    if state.ready and state.engine is not None:
        try:
            database_ready = await run_in_threadpool(check_database, state.engine)
        except Exception:
            # Never expose connection strings or driver details in readiness responses/logs.
            database_ready = False
    if not state.ready or not database_ready:
        request_id = getattr(request.state, "request_id", "")
        return error_response(
            503, "SERVICE_UNAVAILABLE", "Service temporarily unavailable.", request_id
        )
    return JSONResponse({"status": "ready"})
