"""Apply the table privileges required by the migrated runtime schema."""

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
        connection.execute(text(f"GRANT SELECT, INSERT ON TABLE access_scopes TO {quoted_role}"))
        connection.execute(
            text(f"GRANT SELECT ON TABLE users, assignments, substitutions TO {quoted_role}")
        )
        connection.execute(
            text(
                "REVOKE UPDATE (full_name, position, work_email, normalized_email, "
                "notifications_enabled, version, updated_at) ON TABLE users "
                f"FROM {quoted_role}"
            )
        )
        connection.execute(
            text(
                "GRANT UPDATE (full_name, position, work_email, normalized_email, "
                f"notifications_enabled, version, updated_at) ON TABLE users TO {quoted_role}"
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
        connection.execute(
            text(
                "REVOKE ALL PRIVILEGES ON TABLE regions, climate_cities, building_norms, "
                "building_norm_factors, organizations, service_zones, offices, "
                f"passport_versions, office_responsibles FROM {quoted_role}"
            )
        )
        connection.execute(
            text(
                "GRANT SELECT ON TABLE regions, climate_cities, building_norms, "
                f"building_norm_factors, organizations, service_zones TO {quoted_role}"
            )
        )
        connection.execute(text(f"GRANT SELECT, INSERT, UPDATE ON TABLE offices TO {quoted_role}"))
        connection.execute(
            text(f"GRANT SELECT, INSERT ON TABLE passport_versions TO {quoted_role}")
        )
        connection.execute(
            text(f"GRANT SELECT, INSERT, UPDATE ON TABLE office_responsibles TO {quoted_role}")
        )
        connection.execute(
            text(
                "REVOKE ALL PRIVILEGES ON TABLE dictionaries, dictionary_items, "
                f"custom_field_definitions FROM {quoted_role}"
            )
        )
        connection.execute(text(f"GRANT SELECT ON TABLE dictionaries TO {quoted_role}"))
        connection.execute(
            text(
                "GRANT SELECT, INSERT, UPDATE ON TABLE dictionary_items, "
                f"custom_field_definitions TO {quoted_role}"
            )
        )
        connection.execute(
            text(
                "REVOKE ALL PRIVILEGES ON TABLE equipment, meters, readings, "
                "reading_periods, tariffs, weather, baselines, energy_indicators, "
                "mv_results, v_consumption_intervals, v_monthly_consumption "
                f"FROM {quoted_role}"
            )
        )
        connection.execute(
            text(f"REVOKE UPDATE (custom, updated_at) ON TABLE equipment FROM {quoted_role}")
        )
        connection.execute(
            text(
                "REVOKE INSERT (id, office_id, month, created_at, updated_at) "
                f"ON TABLE reading_periods FROM {quoted_role}"
            )
        )
        connection.execute(
            text(f"GRANT SELECT, INSERT, UPDATE ON TABLE equipment TO {quoted_role}")
        )
        connection.execute(text(f"GRANT SELECT, INSERT ON TABLE meters TO {quoted_role}"))
        # A channel keeps its serial number in meters (DATABASE.md). Only that column
        # is writable so resource, unit, initial value and installed date stay fixed.
        connection.execute(text(f"REVOKE UPDATE (serial) ON TABLE meters FROM {quoted_role}"))
        connection.execute(text(f"GRANT UPDATE (serial) ON TABLE meters TO {quoted_role}"))
        connection.execute(text(f"GRANT SELECT, INSERT, UPDATE ON TABLE readings TO {quoted_role}"))
        connection.execute(
            text(
                "GRANT SELECT ON TABLE tariffs, weather, baselines, "
                f"energy_indicators, mv_results TO {quoted_role}"
            )
        )
        # Lazy period creation may only insert these columns; status and version keep
        # their database defaults and can never be chosen by the request.
        connection.execute(text(f"GRANT SELECT ON TABLE reading_periods TO {quoted_role}"))
        connection.execute(
            text(
                "GRANT INSERT (id, office_id, month, created_at, updated_at) "
                f"ON TABLE reading_periods TO {quoted_role}"
            )
        )
        connection.execute(
            text(
                "GRANT SELECT ON TABLE v_consumption_intervals, "
                f"v_monthly_consumption TO {quoted_role}"
            )
        )
        connection.execute(
            text(
                "REVOKE ALL PRIVILEGES ON TABLE visitor_counts, comfort_reports, "
                f"attachments, attachment_links FROM {quoted_role}"
            )
        )
        connection.execute(
            text(f"GRANT SELECT, INSERT, UPDATE ON TABLE visitor_counts TO {quoted_role}")
        )
        connection.execute(text(f"GRANT SELECT, INSERT ON TABLE comfort_reports TO {quoted_role}"))
        connection.execute(text(f"GRANT SELECT, INSERT ON TABLE attachments TO {quoted_role}"))
        connection.execute(
            text(f"GRANT SELECT, INSERT, UPDATE ON TABLE attachment_links TO {quoted_role}")
        )
finally:
    engine.dispose()
