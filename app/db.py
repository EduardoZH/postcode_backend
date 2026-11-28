"""Synchronous database configuration and readiness checks."""

from __future__ import annotations

import os

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session, sessionmaker


def database_url() -> str | None:
    return os.getenv("DATABASE_URL")


def demo_enabled() -> bool:
    return os.getenv("DEMO_MODE") == "true"


def demo_database_urls(primary_dsn: str, demo_dsn: str) -> tuple[URL, URL]:
    """Require two explicitly named PostgreSQL databases before opening either."""
    try:
        primary, demo = make_url(primary_dsn), make_url(demo_dsn)
    except (ArgumentError, ValueError):
        raise ValueError("Invalid primary or demo database URL") from None
    for url in (primary, demo):
        if (
            url.get_backend_name() != "postgresql"
            or not url.database
            or len(url.database.encode()) > 63
            or url.query
        ):
            raise ValueError("Explicit PostgreSQL database names without URL options are required")
    if primary.database == demo.database:
        raise ValueError("Demo and primary databases must have distinct names")
    return primary, demo


def limited_runtime_role(db: Connection | Session, role: str | None = None) -> bool | None:
    """A dedicated runtime role must be able to log in and carry no elevated rights."""
    attributes = db.scalar(
        text("""
            SELECT rolcanlogin AND NOT (
                rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                OR EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid)
                OR EXISTS (SELECT FROM pg_database WHERE datdba=pg_roles.oid)
            )
            FROM pg_roles WHERE rolname=COALESCE(:role, current_user)
        """),
        {"role": role},
    )
    if attributes is False:
        return False
    # Membership is forbidden above, so direct and PUBLIC ACLs are the complete
    # grant sources. Missing roles still need a safe PUBLIC baseline before creation.
    safe = db.scalar(
        text("""
        WITH runtime AS (
            SELECT COALESCE((SELECT oid FROM pg_roles
                WHERE rolname=COALESCE(:role,current_user)),0) AS oid
        ), namespaces AS (
            SELECT * FROM pg_namespace WHERE nspname NOT LIKE 'pg_temp_%'
                AND nspname NOT LIKE 'pg_toast_temp_%'
        ), allowed AS (
            SELECT name, rights FROM (VALUES
                ('alembic_version',ARRAY['SELECT']),
                ('access_scopes',ARRAY['SELECT','INSERT']),
                ('users',ARRAY['SELECT']),
                ('assignments',ARRAY['SELECT']), ('substitutions',ARRAY['SELECT']),
                ('sessions',ARRAY['SELECT','INSERT','UPDATE']),
                ('login_attempts',ARRAY['SELECT','INSERT','UPDATE','DELETE']),
                ('audit_events',ARRAY['SELECT','INSERT']),
                ('idempotency_records',ARRAY['SELECT','INSERT','UPDATE']),
                ('background_jobs',ARRAY['SELECT','INSERT','UPDATE']),
                ('offices',ARRAY['SELECT','INSERT','UPDATE']),
                ('passport_versions',ARRAY['SELECT','INSERT']),
                ('regions',ARRAY['SELECT']),
                ('climate_cities',ARRAY['SELECT']),
                ('building_norms',ARRAY['SELECT']),
                ('building_norm_factors',ARRAY['SELECT']),
                ('organizations',ARRAY['SELECT']),
                ('service_zones',ARRAY['SELECT']),
                ('office_responsibles',ARRAY['SELECT','INSERT','UPDATE']),
                ('dictionaries',ARRAY['SELECT']),
                ('dictionary_items',ARRAY['SELECT','INSERT','UPDATE']),
                ('custom_field_definitions',ARRAY['SELECT','INSERT','UPDATE']),
                ('equipment',ARRAY['SELECT','INSERT','UPDATE']),
                ('meters',ARRAY['SELECT','INSERT']),
                ('readings',ARRAY['SELECT','INSERT','UPDATE']),
                ('reading_periods',ARRAY['SELECT']),
                ('tariffs',ARRAY['SELECT']),
                ('weather',ARRAY['SELECT']),
                ('baselines',ARRAY['SELECT']),
                ('energy_indicators',ARRAY['SELECT']),
                ('mv_results',ARRAY['SELECT']),
                ('visitor_counts',ARRAY['SELECT','INSERT','UPDATE']),
                ('comfort_reports',ARRAY['SELECT','INSERT']),
                ('attachments',ARRAY['SELECT','INSERT']),
                ('attachment_links',ARRAY['SELECT','INSERT','UPDATE']),
                ('v_consumption_intervals',ARRAY['SELECT']),
                ('v_monthly_consumption',ARRAY['SELECT'])
            ) AS matrix(name,rights)
        ), allowed_columns(name,column_name,rights) AS (
            SELECT name, column_name, rights FROM (VALUES
                ('equipment','custom',ARRAY['UPDATE']),
                ('equipment','updated_at',ARRAY['UPDATE']),
                ('meters','serial',ARRAY['UPDATE']),
                ('reading_periods','id',ARRAY['INSERT']),
                ('reading_periods','office_id',ARRAY['INSERT']),
                ('reading_periods','month',ARRAY['INSERT']),
                ('reading_periods','created_at',ARRAY['INSERT']),
                ('reading_periods','updated_at',ARRAY['INSERT']),
                ('users','full_name',ARRAY['UPDATE']),
                ('users','position',ARRAY['UPDATE']),
                ('users','work_email',ARRAY['UPDATE']),
                ('users','normalized_email',ARRAY['UPDATE']),
                ('users','notifications_enabled',ARRAY['UPDATE']),
                ('users','version',ARRAY['UPDATE']),
                ('users','updated_at',ARRAY['UPDATE'])
            ) AS column_matrix(name,column_name,rights)
        )
        SELECT NOT EXISTS (
            SELECT 1 FROM pg_database d, runtime r,
                LATERAL aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
            WHERE d.datname=current_database() AND a.grantee IN (0,r.oid)
                AND (a.privilege_type='CREATE' OR a.is_grantable)
            UNION ALL
            SELECT 1 FROM namespaces n, runtime r
            WHERE n.nspowner=r.oid
            UNION ALL
            SELECT 1 FROM namespaces n, runtime r,
                LATERAL aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
            WHERE a.grantee IN (0,r.oid) AND
                (a.privilege_type='CREATE' OR a.is_grantable)
            UNION ALL
            SELECT 1 FROM pg_class c JOIN namespaces n ON n.oid=c.relnamespace, runtime r
            WHERE c.relowner=r.oid
            UNION ALL
            SELECT 1 FROM pg_proc p JOIN namespaces n ON n.oid=p.pronamespace, runtime r
            WHERE p.proowner=r.oid
            UNION ALL
            SELECT 1 FROM pg_type t JOIN namespaces n ON n.oid=t.typnamespace, runtime r
            WHERE t.typowner=r.oid
            UNION ALL
            SELECT 1 FROM pg_class c JOIN namespaces n ON n.oid=c.relnamespace
            JOIN allowed v ON v.name=c.relname, runtime r,
                LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) a
            WHERE a.grantee IN (0,r.oid)
                AND (NOT a.privilege_type=ANY(v.rights) OR a.is_grantable)
            UNION ALL
            SELECT 1 FROM pg_attribute col JOIN pg_class c ON c.oid=col.attrelid
            JOIN namespaces n ON n.oid=c.relnamespace
                AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
            LEFT JOIN allowed_columns ac ON ac.name=c.relname AND ac.column_name=col.attname,
                runtime r, LATERAL aclexplode(col.attacl) a
            WHERE (
                a.grantee = 0
                OR (a.grantee = r.oid
                    AND (ac.rights IS NULL OR NOT a.privilege_type=ANY(ac.rights)
                         OR a.is_grantable))
            )
        )
    """),
        {"role": role},
    )
    return attributes if safe else False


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
