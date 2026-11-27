"""
app/state.py — Shared application-level state.

AppState is attached to app.state and injected via FastAPI dependency injection.
Keeps startup/readiness flag and a placeholder for the future DB connection hook (B02).
"""

from __future__ import annotations

from fastapi import Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker


class AppState:
    """Mutable application state threaded through the ASGI lifecycle."""

    def __init__(self) -> None:
        self.ready: bool = False
        self.engine: Engine | None = None
        self.session_factory: sessionmaker | None = None
        self.demo_engine: Engine | None = None
        self.demo_session_factory: sessionmaker | None = None


def get_app_state(request: Request) -> AppState:
    """FastAPI dependency — returns the shared AppState from app.state."""
    return request.app.state.app_state  # type: ignore[no-any-return]
