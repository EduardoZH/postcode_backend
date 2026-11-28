"""
app/main.py — Application entry point.

ASGI entry: app.main:app

Routes
------
/health/live   — liveness
/health/ready  — readiness (503 before startup, 200 after)
/api/v1        — reserved prefix for public operations (future tasks)

Error handling
--------------
All HTTP errors, validation failures and unhandled exceptions return
application/json ErrorEnvelope with a server-generated request_id.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.access import router as access_router
from app.attendance import router as attendance_router
from app.branches import router as branches_router
from app.comfort import router as comfort_router
from app.custom_fields import router as custom_fields_router
from app.db import database_url, make_engine, make_session_factory
from app.directories import router as directories_router
from app.equipment import router as equipment_router
from app.errors import (
    http_exception_handler,
    json_decode_error_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from app.files import UploadSizeLimitMiddleware, cleanup_temp_files
from app.files import router as files_router
from app.health import router as health_router
from app.lookups import router as lookups_router
from app.middleware import RequestIDMiddleware
from app.periods import router as periods_router
from app.profile import router as profile_router
from app.readings import router as readings_router
from app.state import AppState, get_app_state

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

logger = logging.getLogger(__name__)

# FastAPI 0.165 materialises included routers lazily on first use. Two applications
# created in parallel (the concurrency tests do this) can otherwise build the same
# Pydantic body TypeAdapter concurrently and fail with a missing core schema. Route
# materialisation is a startup-only operation, so serialise it.
_APP_BUILD_LOCK = threading.Lock()


def _materialize_routes(application: FastAPI) -> None:
    for route in application.routes:
        for method_name in ("effective_candidates", "effective_low_priority_routes"):
            build = getattr(route, method_name, None)
            if callable(build):
                build()


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """ASGI lifespan — runs startup logic, marks app ready, then tears down."""
    state: AppState = application.state.app_state

    logger.info("startup: beginning initialisation")
    try:
        cleanup_temp_files()
    except OSError:
        logger.warning("startup: abandoned upload cleanup failed")
    url = database_url()
    if url:
        try:
            state.engine = make_engine(url)
            state.session_factory = make_session_factory(state.engine)
        except Exception:
            logger.warning("startup: database configuration unavailable")
    state.ready = True  # App startup completed; readiness additionally verifies DB.
    logger.info("startup: complete")

    yield

    # Shutdown
    state.ready = False
    logger.info("shutdown: application stopping")
    if state.engine is not None:
        await run_in_threadpool(state.engine.dispose)
        state.engine = None
        state.session_factory = None
    if state.demo_engine is not None:
        await run_in_threadpool(state.demo_engine.dispose)
        state.demo_engine = None
        state.demo_session_factory = None


def create_app() -> FastAPI:
    """Factory — creates and wires a fresh FastAPI application instance."""
    app_state = AppState()

    application = FastAPI(
        title="EMS/CMMS Backend",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    # Attach shared state before anything else
    application.state.app_state = app_state

    # Dependency override so get_app_state resolves for this instance
    application.dependency_overrides[get_app_state] = lambda: application.state.app_state

    # Middleware — outermost first (request_id before everything)
    application.add_middleware(RequestIDMiddleware)
    application.add_middleware(UploadSizeLimitMiddleware)

    # Exception handlers — most specific first
    application.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(json.JSONDecodeError, json_decode_error_handler)  # type: ignore[arg-type]
    application.add_exception_handler(Exception, unhandled_exception_handler)

    # Routers. FastAPI defers included-router materialisation until the first request;
    # build it under a process lock so concurrent app creation cannot race Pydantic.
    with _APP_BUILD_LOCK:
        application.include_router(health_router)
        application.include_router(access_router)
        application.include_router(branches_router)
        application.include_router(equipment_router)
        application.include_router(readings_router)
        application.include_router(periods_router)
        application.include_router(attendance_router)
        application.include_router(comfort_router)
        application.include_router(files_router)
        application.include_router(profile_router)
        application.include_router(lookups_router)
        application.include_router(directories_router)
        application.include_router(custom_fields_router)
        _materialize_routes(application)

    return application


# Module-level singleton for Uvicorn: uvicorn app.main:app
app = create_app()
