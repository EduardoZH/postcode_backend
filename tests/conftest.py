"""
tests/conftest.py — shared pytest fixtures for B01 HTTP tests.

The test client simulates pre-startup and post-startup states.
Test routes for error shape verification are registered here (not in production app).
"""

from __future__ import annotations

import contextlib

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import create_engine

from app.main import create_app


class _ValidateBody(BaseModel):
    name: str  # required


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_client(ready: bool, with_error_routes: bool = False) -> TestClient:
    """
    Build a fresh app instance and TestClient.

    We create a fresh app to avoid cross-test state pollution.
    ``raise_server_exceptions=False`` lets us test 500 responses as HTTP.

    When ``ready=True`` the lifespan runs (startup sets ready=True).
    When ``ready=False`` we do NOT enter the lifespan context manager so the
    app is in its pre-startup state without manually overriding any flag.
    """
    application = create_app()
    # B01 HTTP tests isolate lifecycle/error behavior from PostgreSQL. Real DB readiness
    # is exercised by tests/integration/test_db_smoke.py.
    if ready:
        application.state.app_state.engine = create_engine("sqlite://")
        application.state.app_state.session_factory = None

    if with_error_routes:

        @application.post("/test/validate")
        async def _validate(body: _ValidateBody) -> dict:  # type: ignore[return]
            return {"name": body.name}

        @application.get("/test/crash")
        async def _crash() -> None:
            raise RuntimeError("synthetic internal error — do not expose")

        @application.get("/test/method-only")
        async def _method_only() -> dict:
            return {"ok": True}

    # Patch dependency override for the new app instance
    from app.state import get_app_state

    application.dependency_overrides[get_app_state] = lambda: application.state.app_state

    client = TestClient(application, raise_server_exceptions=False)

    if ready:
        # Enter the client context — lifespan runs startup → sets ready=True
        client.__enter__()
    # When ready=False we do NOT call __enter__(), so lifespan never runs and
    # ready stays False. The httpx transport is initialised lazily on first request.

    return client


# ---------------------------------------------------------------------------
# Fixtures: post-startup (ready=True)
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(monkeypatch) -> TestClient:
    monkeypatch.setattr("app.health.check_database", lambda _engine: True)
    c = _make_client(ready=True)
    yield c
    c.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Fixtures: pre-startup (ready=False) for readiness pre-startup test
# ---------------------------------------------------------------------------


@pytest.fixture()
def not_ready_client() -> TestClient:
    c = _make_client(ready=False)
    yield c
    # No lifespan was started, so no __exit__ needed; close the transport if open.
    with contextlib.suppress(Exception):
        c.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Error-shape test helpers registered as app routes ONLY inside tests
# ---------------------------------------------------------------------------


@pytest.fixture()
def client_with_error_routes(monkeypatch) -> TestClient:
    monkeypatch.setattr("app.health.check_database", lambda _engine: True)
    c = _make_client(ready=True, with_error_routes=True)
    yield c
    c.__exit__(None, None, None)
