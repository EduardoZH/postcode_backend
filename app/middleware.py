"""
app/middleware.py — Request-ID injection and operational logging middleware.

Generates a unique request_id per request, attaches it to request.state,
and emits a structured log line after the response is sent.

Operational records exclude request bodies, cookie values, and raw exception details.
"""

from __future__ import annotations

import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.errors import unhandled_exception_handler

logger = logging.getLogger(__name__)

_SENSITIVE_HEADERS = frozenset({"cookie", "authorization", "x-api-key"})


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Attach a server-generated request_id to every request and log the outcome."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id

        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            # Handle unhandled exceptions here so the operational log records
            # status=500 and error_code=INTERNAL_ERROR, and Starlette/Uvicorn
            # does not re-raise and emit raw exception text/tracebacks.
            response = await unhandled_exception_handler(request, exc)
        duration_ms = round((time.perf_counter() - start) * 1000, 1)

        # Operational log — no request bodies, no cookie values, no stack traces.
        error_code = response.headers.get("X-Error-Code")
        logger.info(
            "request_id=%s method=%s path=%s status=%d duration_ms=%.1f%s",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
            f" error_code={error_code}" if error_code else "",
        )

        response.headers["X-Request-ID"] = request_id
        return response


def get_request_id(request: Request) -> str:
    """Extract the server-generated request_id from request state."""
    return getattr(request.state, "request_id", "unknown")
