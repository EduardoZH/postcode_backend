"""Give the runtime role read access to Alembic's revision marker."""

from __future__ import annotations

import os
import re

from sqlalchemy import create_engine, text

url = os.environ["MIGRATION_DATABASE_URL"]
app_role = os.environ["APP_ROLE"]
if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", app_role):
    raise SystemExit("APP_ROLE must be a simple PostgreSQL role name")

engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
try:
    with engine.begin() as connection:
        connection.execute(text(f'GRANT SELECT ON TABLE alembic_version TO "{app_role}"'))
finally:
    engine.dispose()
