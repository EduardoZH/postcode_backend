"""Create the configured local demo database when demo mode is enabled."""

from __future__ import annotations

import os

import psycopg
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from app.db import demo_database_urls, demo_enabled, limited_runtime_role


def main() -> None:
    if not demo_enabled():
        raise SystemExit("DEMO_MODE=true is required to prepare the demo database")
    try:
        primary, demo = demo_database_urls(
            os.environ["MIGRATION_DATABASE_URL"], os.environ["DEMO_MIGRATION_DATABASE_URL"]
        )
        primary_runtime, runtime = demo_database_urls(
            os.environ["DATABASE_URL"], os.environ["DEMO_DATABASE_URL"]
        )
        admin = make_url(os.environ["POSTGRES_ADMIN_URL"])
    except (ValueError, ArgumentError):
        raise SystemExit("Invalid local demo database configuration") from None
    app_role = os.environ["APP_ROLE"]
    migrator_role = os.environ["MIGRATOR_ROLE"]
    app_password = os.environ["APP_PASSWORD"]
    database = demo.database
    if (
        not app_role
        or len(app_role.encode()) > 63
        or "\0" in app_role
        or not migrator_role
        or len(migrator_role.encode()) > 63
        or "\0" in migrator_role
        or app_role in {migrator_role, admin.username}
        or primary_runtime.username != app_role
        or primary_runtime.database != primary.database
        or runtime.password != app_password
        or primary_runtime.password != app_password
        or runtime.username != app_role
        or primary.username != migrator_role
        or demo.username != migrator_role
        or runtime.database != database
        or admin.database != "postgres"
        or admin.get_backend_name() != "postgresql"
        or admin.query
        or not admin.host
        or any(
            (url.host, url.port or 5432) != (admin.host, admin.port or 5432)
            for url in (primary, demo, primary_runtime, runtime)
        )
    ):
        raise SystemExit("Demo provisioning requires distinct local databases and limited roles")

    engine = create_engine(admin, isolation_level="AUTOCOMMIT", hide_parameters=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT pg_advisory_lock(311675291)"))
            if connection.scalar(text("SELECT current_database()")) != admin.database:
                raise SystemExit("Unexpected administration database")
            owners = dict(
                connection.execute(
                    text("""
                        SELECT datname, pg_get_userbyid(datdba) FROM pg_database
                        WHERE datname IN (:primary, :demo)
                    """),
                    {"primary": primary.database, "demo": database},
                ).all()
            )
            if owners.get(primary.database) != migrator_role or (
                database in owners and owners[database] != migrator_role
            ):
                raise SystemExit("Unexpected primary or demo database owner")
            limited_role = limited_runtime_role(connection, app_role)
            if limited_role is False:
                raise SystemExit("The configured runtime role is privileged or cannot log in")
            # Finish every read-only preflight before creating a role/database or
            # granting access. Check both databases, including PUBLIC rights.
            for target in (primary, demo):
                exists = target.database in owners
                check_url = admin.set(database=target.database if exists else primary.database)
                audit_engine = create_engine(
                    check_url, hide_parameters=True, connect_args={"connect_timeout": 5}
                )
                try:
                    with audit_engine.connect() as audit:
                        if limited_runtime_role(audit, app_role) is False:
                            raise SystemExit("Runtime privileges exceed the B04 policy")
                finally:
                    audit_engine.dispose()
                runtime_url = primary_runtime if target == primary else runtime
                probes = [target]
                if limited_role is not None:
                    probes.append(runtime_url)
                for probe in probes:
                    probe = probe.set(database=target.database if exists else primary.database)
                    probe_engine = create_engine(
                        probe, hide_parameters=True, connect_args={"connect_timeout": 5}
                    )
                    try:
                        with probe_engine.connect() as session:
                            if session.scalar(text("SELECT current_database()")) != probe.database:
                                raise SystemExit("Unexpected preflight database")
                    finally:
                        probe_engine.dispose()
            if limited_role is None:
                with connection.connection.driver_connection.cursor() as cursor:
                    cursor.execute(
                        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                            sql.Identifier(app_role), sql.Literal(app_password)
                        )
                    )
            quote = engine.dialect.identifier_preparer.quote_identifier
            if database not in owners:
                connection.exec_driver_sql(
                    f"CREATE DATABASE {quote(database)} OWNER {quote(migrator_role)}"
                )
            connection.exec_driver_sql(
                f"GRANT CONNECT ON DATABASE {quote(database)}, {quote(primary.database)} "
                f"TO {quote(app_role)}"
            )
    except (psycopg.Error, SQLAlchemyError):
        raise SystemExit("Could not prepare the local demo database") from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
