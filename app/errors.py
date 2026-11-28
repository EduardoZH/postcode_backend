"""
app/errors.py — Canonical error envelope matching API_CONTRACT.yaml §Error / §ErrorEnvelope.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


def _error_body(
    code: str,
    message: str,
    request_id: str,
    fields: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "fields": fields or {},
            "details": details or {},
            "request_id": request_id,
        }
    }


def _response(
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    fields: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers = {"X-Request-ID": request_id, "X-Error-Code": code}
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        status_code=status_code,
        content=_error_body(code, message, request_id, fields, details),
        headers=headers,
        media_type="application/json",
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    request_id = request.state.request_id
    status = exc.status_code

    code = (exc.headers or {}).get("X-Error-Code")
    if code:
        retry = (exc.headers or {}).get("Retry-After")
        headers = {"Retry-After": retry} if retry else None
        messages = {
            "UNAUTHENTICATED": "Authentication required.",
            "CSRF_INVALID": "CSRF token is invalid.",
            "CONTEXT_EXPIRED": "Selected context is no longer valid.",
            "FORBIDDEN": "Access denied.",
            "NOT_FOUND": "Resource not found.",
            "SCOPE_FORBIDDEN": "Access denied.",
            "RATE_LIMITED": "Too many attempts.",
            "PRECONDITION_REQUIRED": "A required conditional header is missing.",
            "VERSION_CONFLICT": "The resource version has changed.",
            "IDEMPOTENCY_CONFLICT": "This idempotency key was used for a different request.",
            "FILE_TOO_LARGE": "The uploaded file exceeds the allowed size.",
            "UNSUPPORTED_FILE": "The uploaded file is not a supported image.",
            "PERIOD_CLOSED": "The period is closed.",
            "DUPLICATE": "A record with the same unique value already exists.",
            "BRANCH_INACTIVE": "The branch is not active.",
            "EQUIPMENT_INACTIVE": "The equipment is not active.",
            "INVALID_TRANSITION": "The command is not allowed in the current state.",
            "READING_WARNING": "The reading requires explicit acknowledgement.",
            "BAD_REQUEST": "The request is invalid.",
        }
        return _response(
            status, code, messages.get(code, "Request denied."), request_id, extra_headers=headers
        )

    if status == 404:
        return _response(404, "NOT_FOUND", "Resource not found.", request_id)
    if status == 405:
        allow = exc.headers.get("Allow", "") if exc.headers else ""
        return _response(
            405,
            "METHOD_NOT_ALLOWED",
            "Method not allowed.",
            request_id,
            extra_headers={"Allow": allow} if allow else None,
        )
    if status == 503:
        return _response(503, "SERVICE_UNAVAILABLE", "Service temporarily unavailable.", request_id)

    # Generic HTTP error — neutral message, no internal details
    return _response(status, "HTTP_ERROR", "An error occurred.", request_id)


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    request_id = request.state.request_id

    # FastAPI wraps JSON syntax errors as RequestValidationError with type "json_invalid".
    # These must be reported as 400 BAD_REQUEST, not 422 VALIDATION_ERROR.
    errors = exc.errors()
    if any(e.get("type") == "json_invalid" for e in errors):
        return _response(400, "BAD_REQUEST", "Invalid JSON syntax.", request_id)

    fields: dict[str, str] = {}
    for err in errors:
        loc = err.get("loc", ())
        # skip 'body' prefix
        field_parts = [str(p) for p in loc if p != "body"]
        key = ".".join(field_parts) if field_parts else "body"
        fields[key] = err.get("msg", "Invalid value.")
    return _response(422, "VALIDATION_ERROR", "Validation failed.", request_id, fields=fields)


async def json_decode_error_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = request.state.request_id
    return _response(400, "BAD_REQUEST", "Invalid JSON syntax.", request_id)


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = request.state.request_id
    # Log only neutral context — do NOT use logger.exception() which emits the full traceback.
    # Raw exception text, stack frames and exc values must not appear in operational logs.
    logger.error(
        "Unhandled exception request_id=%s path=%s type=%s",
        request_id,
        request.url.path,
        type(exc).__name__,
    )
    return _response(500, "INTERNAL_ERROR", "An unexpected error occurred.", request_id)
