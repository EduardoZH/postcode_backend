"""Preflight failures must precede mutations, including with effective PUBLIC grants."""

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.db import limited_runtime_role
from app.main import create_app
from docker.prepare_demo_db import main


@pytest.fixture
def admin():
    engine = create_engine(os.environ["POSTGRES_ADMIN_URL"])
    try:
        yield engine
    finally:
        engine.dispose()


def snapshot(admin):
    with admin.connect() as conn:
        roles = conn.execute(
            text("SELECT rolname,rolpassword,rolcreatedb FROM pg_authid ORDER BY 1")
        ).all()
        databases = conn.execute(
            text("SELECT datname,datacl::text FROM pg_database ORDER BY 1")
        ).all()
    from sqlalchemy.engine import make_url

    state = []
    for setting in ("MIGRATION_DATABASE_URL", "DEMO_MIGRATION_DATABASE_URL"):
        database = make_url(os.environ[setting]).database
        if database not in {row[0] for row in databases}:
            continue
        target = create_engine(admin.url.set(database=database))
        try:
            with target.connect() as conn:
                state.append(
                    conn.execute(
                        text(
                            "SELECT relname,relowner,relacl::text FROM pg_class "
                            "WHERE relnamespace='public'::regnamespace ORDER BY relname"
                        )
                    ).all()
                )
                for table in ("users", "assignments", "sessions", "access_scopes"):
                    if conn.scalar(text("SELECT to_regclass(:name)"), {"name": table}):
                        state.append(
                            conn.scalar(
                                text(
                                    "SELECT md5(COALESCE(string_agg(value, ',' "
                                    "ORDER BY value),'')) "
                                    "FROM (SELECT row_to_json(t)::text AS value "
                                    f"FROM {table} t) rows"
                                )
                            )
                        )
        finally:
            target.dispose()
    return roles, databases, state


@pytest.mark.parametrize("setting", ["DATABASE_URL", "DEMO_DATABASE_URL"])
def test_bad_credentials_no_mutation(admin, monkeypatch, setting):
    from sqlalchemy.engine import make_url

    url = make_url(os.environ[setting]).set(password="incorrect-synthetic-password")
    monkeypatch.setenv(setting, url.render_as_string(hide_password=False))
    before = snapshot(admin)
    with pytest.raises(SystemExit):
        main()
    assert snapshot(admin) == before


def test_existing_role_preserved_and_bad_real_password(admin, monkeypatch):
    before = snapshot(admin)
    main()
    assert snapshot(admin) == before
    from sqlalchemy.engine import make_url

    for setting in ("DATABASE_URL", "DEMO_DATABASE_URL"):
        url = make_url(os.environ[setting]).set(password="wrong-but-consistent-password")
        monkeypatch.setenv(setting, url.render_as_string(hide_password=False))
    monkeypatch.setenv("APP_PASSWORD", "wrong-but-consistent-password")
    with pytest.raises(SystemExit):
        main()
    assert snapshot(admin) == before


@pytest.mark.parametrize("database", ["DATABASE_URL", "DEMO_DATABASE_URL"])
@pytest.mark.parametrize(
    "grant,revoke",
    [
        ("GRANT CREATE ON SCHEMA public TO {role}", "REVOKE CREATE ON SCHEMA public FROM {role}"),
        ("GRANT UPDATE ON users TO {role}", "REVOKE UPDATE ON users FROM {role}"),
        (
            "GRANT UPDATE (full_name) ON users TO PUBLIC",
            "REVOKE UPDATE (full_name) ON users FROM PUBLIC",
        ),
        ("GRANT CREATE ON SCHEMA public TO PUBLIC", "REVOKE CREATE ON SCHEMA public FROM PUBLIC"),
        ("ALTER TABLE users OWNER TO {role}", "ALTER TABLE users OWNER TO {migrator}"),
        ("ALTER ROLE {role} CREATEDB", "ALTER ROLE {role} NOCREATEDB"),
        ("GRANT pg_read_all_data TO {role}", "REVOKE pg_read_all_data FROM {role}"),
    ],
)
def test_privileged_runtime_rejected_before_mutation(admin, database, grant, revoke):
    from sqlalchemy.engine import make_url

    url = make_url(os.environ["POSTGRES_ADMIN_URL"]).set(
        database=make_url(os.environ[database]).database
    )
    audit = create_engine(url)
    role = os.environ["APP_ROLE"]
    quote = audit.dialect.identifier_preparer.quote_identifier
    args = {"role": quote(role), "migrator": quote(os.environ["MIGRATOR_ROLE"])}
    try:
        with audit.begin() as conn:
            conn.execute(text(grant.format(**args)))
        before = snapshot(admin)
        with audit.connect() as conn:
            assert limited_runtime_role(conn, role) is False
        with pytest.raises(SystemExit):
            main()
        assert snapshot(admin) == before
        with TestClient(create_app()) as client:
            assert client.get("/api/v1/demo/personas").status_code == 503
    finally:
        with audit.begin() as conn:
            conn.execute(text(revoke.format(**args)))
            if grant.startswith("ALTER TABLE"):
                conn.execute(text(f"GRANT SELECT ON users TO {args['role']}"))
                # B08 profile writes need these column grants after ownership is restored.
                conn.execute(
                    text(
                        "GRANT UPDATE (full_name, position, work_email, normalized_email, "
                        f"notifications_enabled, version, updated_at) ON users TO {args['role']}"
                    )
                )
        audit.dispose()


def test_absent_demo_bad_credentials_and_new_role_mismatch(admin, monkeypatch):
    from sqlalchemy.engine import make_url

    for setting in ("DEMO_DATABASE_URL", "DEMO_MIGRATION_DATABASE_URL"):
        url = make_url(os.environ[setting]).set(database="r3_never_create")
        monkeypatch.setenv(setting, url.render_as_string(hide_password=False))
    for setting in ("DATABASE_URL", "DEMO_DATABASE_URL"):
        url = make_url(os.environ[setting]).set(password="incorrect-consistent-password")
        monkeypatch.setenv(setting, url.render_as_string(hide_password=False))
    monkeypatch.setenv("APP_PASSWORD", "incorrect-consistent-password")
    before = snapshot(admin)
    with pytest.raises(SystemExit):
        main()
    assert snapshot(admin) == before
    monkeypatch.setenv("APP_ROLE", "r3_never_create_role")
    for setting in ("DATABASE_URL", "DEMO_DATABASE_URL"):
        url = make_url(os.environ[setting]).set(username="r3_never_create_role")
        monkeypatch.setenv(setting, url.render_as_string(hide_password=False))
    monkeypatch.setenv("APP_PASSWORD", "different-creation-password")
    with pytest.raises(SystemExit):
        main()
    assert snapshot(admin) == before
