"""Synchronous database configuration and readiness checks."""

from __future__ import annotations

import os

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker


def database_url() -> str | None:
    return os.getenv("DATABASE_URL")


def make_engine(url: str) -> Engine:
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_timeout=3,
        connect_args={"connect_timeout": 3, "options": "-c statement_timeout=3000"},
    )


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def expected_revision() -> str:
    config = Config("alembic.ini")
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    if len(heads) != 1:
        raise RuntimeError("Alembic must have exactly one head")
    return heads[0]


def check_database(engine: Engine) -> bool:
    """Check SQL connectivity and that the single Alembic head is installed."""
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
        installed = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one_or_none()
    return installed == expected_revision()
