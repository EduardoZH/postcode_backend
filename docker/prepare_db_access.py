"""Give the runtime role read access to Alembic's revision marker."""

from __future__ import annotations

import os

from sqlalchemy import create_engine, text

from app.db import limited_runtime_role

url = os.environ["MIGRATION_DATABASE_URL"]
app_role = os.environ["APP_ROLE"]
if not app_role or len(app_role.encode()) > 63 or "\0" in app_role:
    raise SystemExit("APP_ROLE must be a valid PostgreSQL identifier")

engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
quoted_role = engine.dialect.identifier_preparer.quote_identifier(app_role)
try:
    with engine.begin() as connection:
        if limited_runtime_role(connection, app_role) is not True:
            raise SystemExit("Runtime privileges exceed the B04 policy")
        connection.execute(
            text(
                f"REVOKE ALL PRIVILEGES ON TABLE access_scopes, users, assignments, "
                f"substitutions, sessions, login_attempts FROM {quoted_role}"
            )
        )
        connection.execute(text(f"GRANT SELECT ON TABLE alembic_version TO {quoted_role}"))
        connection.execute(
            text(
                f"GRANT SELECT ON TABLE access_scopes, users, assignments, substitutions "
                f"TO {quoted_role}"
            )
        )
        connection.execute(text(f"GRANT SELECT, INSERT, UPDATE ON TABLE sessions TO {quoted_role}"))
        connection.execute(
            text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE login_attempts TO {quoted_role}")
        )
        connection.execute(
            text(
                "REVOKE ALL PRIVILEGES ON TABLE audit_events, idempotency_records, background_jobs "
                f"FROM {quoted_role}"
            )
        )
        connection.execute(text(f"GRANT SELECT, INSERT ON TABLE audit_events TO {quoted_role}"))
        connection.execute(
            text(
                "GRANT SELECT, INSERT, UPDATE ON TABLE idempotency_records, background_jobs "
                f"TO {quoted_role}"
            )
        )
finally:
    engine.dispose()
