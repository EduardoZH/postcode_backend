"""Explicit smoke test against a disposable, already migrated PostgreSQL database."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine

from app.db import check_database


def test_postgresql_connection_and_expected_revision() -> None:
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.fail("DATABASE_URL is required for PostgreSQL integration smoke")
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 3})
    try:
        assert check_database(engine)
    finally:
        engine.dispose()
