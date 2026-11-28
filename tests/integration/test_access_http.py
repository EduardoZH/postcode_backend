"""B04 cookie-session HTTP checks against an isolated PostgreSQL database."""

from __future__ import annotations

import hashlib
import os
import secrets

import pytest
from argon2 import PasswordHasher
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.access import cookie_context
from app.main import create_app


@pytest.fixture
def access_client(monkeypatch):
    url = os.getenv("DATABASE_URL")
    admin_url = os.getenv("MIGRATION_DATABASE_URL")
    if not url or not admin_url:
        pytest.fail("DATABASE_URL and MIGRATION_DATABASE_URL are required for B04 HTTP integration")
    monkeypatch.setenv("CSRF_HMAC_KEY", "synthetic-b04-csrf-key-0123456789")
    monkeypatch.setenv("SESSION_TTL_SECONDS", "3600")
    engine = create_engine(url, pool_pre_ping=True)
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    suffix = secrets.token_hex(6)
    user_id, assignment_id, scope_id = f"b04_{suffix}", f"a_{suffix}", f"scope_{suffix}"
    email = f"{suffix}@example.invalid"
    password = "Synthetic test password!"
    with admin_engine.begin() as connection:
        connection.execute(
            text("INSERT INTO access_scopes(kind,id,label) VALUES ('branch',:id,'Test branch')"),
            {"id": scope_id},
        )
        connection.execute(
            text("""INSERT INTO users(id,full_name,work_email,normalized_email,password_hash,status)
            VALUES (:id,'Synthetic Test User',:email,:email,:hash,'active')"""),
            {"id": user_id, "email": email, "hash": PasswordHasher().hash(password)},
        )
        connection.execute(
            text("""INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,valid_from)
            VALUES (:assignment,:user,'E','branch',:scope,'2020-01-01')"""),
            {"assignment": assignment_id, "user": user_id, "scope": scope_id},
        )
    application = create_app()

    @application.get("/test/protected")
    def protected_read(context: dict = Depends(cookie_context)):
        return {"role": context["role"]}

    client = TestClient(application, raise_server_exceptions=False)
    with client:
        yield client, email, password, user_id
    with admin_engine.begin() as connection:
        connection.execute(text("DELETE FROM sessions WHERE actor_id=:id"), {"id": user_id})
        connection.execute(text("DELETE FROM assignments WHERE id=:id"), {"id": assignment_id})
        connection.execute(text("DELETE FROM users WHERE id=:id"), {"id": user_id})
        connection.execute(
            text("DELETE FROM access_scopes WHERE kind='branch' AND id=:id"), {"id": scope_id}
        )
    engine.dispose()
    admin_engine.dispose()


@pytest.mark.parametrize("demo_mode", ["false", "true"])
def test_cookie_login_get_session_csrf_logout_and_generic_401(
    access_client, monkeypatch, demo_mode
):
    monkeypatch.setenv("DEMO_MODE", demo_mode)
    client, email, password, _ = access_client
    missing_login = f"missing-{secrets.token_hex(6)}@example.invalid"
    unknown = client.post("/api/v1/session", json={"login": missing_login, "password": password})
    wrong = client.post("/api/v1/session", json={"login": email, "password": "wrong"})
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json()["error"]["code"] == wrong.json()["error"]["code"] == "UNAUTHENTICATED"

    login = client.post("/api/v1/session", json={"login": email.upper(), "password": password})
    assert login.status_code == 200
    assert client.cookies.get("session").startswith("l1_")
    assert set(login.json()) == {
        "actor",
        "contexts",
        "active_context",
        "business_date",
        "time_zone",
        "csrf_token",
        "menu_keys",
        "capabilities",
    }
    cookie = login.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert "secure" not in cookie
    assert "session" in client.cookies
    token = login.json()["csrf_token"]
    assert client.get("/api/v1/session").json() == login.json()
    current_cookie = client.cookies.get("session")
    legacy_ids = ("l1_" + secrets.token_urlsafe(30), secrets.token_urlsafe(32))
    engine = create_engine(os.environ["MIGRATION_DATABASE_URL"])
    try:
        with engine.begin() as connection:
            for legacy_id in legacy_ids:
                connection.execute(
                    text("""
                    INSERT INTO sessions
                    SELECT :legacy,id.actor_id,id.context_id,id.context_type,
                           id.created_at,id.expires_at,id.revoked_at
                    FROM sessions AS id WHERE id_hash=:current
                """),
                    {
                        "legacy": hashlib.sha256(legacy_id.encode()).hexdigest(),
                        "current": hashlib.sha256(current_cookie.encode()).hexdigest(),
                    },
                )
        for invalid_cookie in legacy_ids:
            client.cookies.clear()
            client.cookies.set("session", invalid_cookie)
            legacy = client.get("/api/v1/session")
            assert legacy.status_code == 401
            assert legacy.json()["error"]["code"] == "UNAUTHENTICATED"
    finally:
        engine.dispose()
        client.cookies.clear()
        client.cookies.set("session", current_cookie)

    first_cookie = client.cookies.get("session")
    second_login = client.post("/api/v1/session", json={"login": email, "password": password})
    second_token = second_login.json()["csrf_token"]
    assert second_token != token
    client.cookies.clear()
    client.cookies.set("session", first_cookie)
    foreign_token = client.put(
        "/api/v1/session/context",
        json={"context_id": login.json()["active_context"]["id"]},
        headers={"X-CSRF-Token": second_token},
    )
    assert foreign_token.status_code == 403
    assert foreign_token.json()["error"]["code"] == "CSRF_INVALID"

    denied = client.put(
        "/api/v1/session/context", json={"context_id": login.json()["active_context"]["id"]}
    )
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "CSRF_INVALID"
    switched = client.put(
        "/api/v1/session/context",
        json={"context_id": login.json()["active_context"]["id"]},
        headers={"X-CSRF-Token": token},
    )
    assert switched.status_code == 200
    logged_out = client.post("/api/v1/session/logout", headers={"X-CSRF-Token": token})
    assert logged_out.status_code == 204 and not logged_out.content
    assert client.get("/api/v1/session").status_code == 401
    client.cookies.set("session", first_cookie)
    assert client.get("/api/v1/session").status_code == 401
    client.cookies.clear()

    limited_login = f"limit-{secrets.token_hex(6)}@example.invalid"
    for _ in range(5):
        limited = client.post("/api/v1/session", json={"login": limited_login, "password": "bad"})
        assert limited.status_code == 401
    limited = client.post("/api/v1/session", json={"login": limited_login, "password": "bad"})
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "900"


def test_demo_routes_use_only_separate_synthetic_database(access_client, monkeypatch):
    client, ordinary_email, ordinary_password, ordinary_user_id = access_client
    demo_url = os.getenv("DEMO_DATABASE_URL")
    if not demo_url:
        pytest.fail("DEMO_DATABASE_URL is required for B04 demo HTTP integration")
    monkeypatch.setenv("DEMO_MODE", "false")
    disabled = client.get("/api/v1/demo/personas")
    assert disabled.status_code == 403
    monkeypatch.setenv("DEMO_MODE", "true")
    primary = make_url(os.environ["DATABASE_URL"])
    alias = primary.set(host="localhost" if primary.host != "localhost" else "127.0.0.1")
    monkeypatch.setenv("DEMO_DATABASE_URL", alias.render_as_string(hide_password=False))
    assert client.get("/api/v1/demo/personas").status_code == 503
    monkeypatch.setenv("DEMO_DATABASE_URL", os.environ["DEMO_MIGRATION_DATABASE_URL"])
    with TestClient(create_app()) as privileged_client:
        assert privileged_client.get("/api/v1/demo/personas").status_code == 503
    monkeypatch.setenv("DEMO_DATABASE_URL", demo_url)
    first = client.get("/api/v1/demo/personas?limit=2")
    assert first.status_code == 200
    assert len(first.json()["items"]) == 2
    next_cursor = first.json()["next_cursor"]
    following = client.get(f"/api/v1/demo/personas?limit=2&cursor={next_cursor}")
    assert following.status_code == 200
    assert first.json()["items"][0]["id"] != following.json()["items"][0]["id"]
    demo = client.post("/api/v1/demo/session", json={"persona_id": "demo_e"})
    assert demo.status_code == 200
    assert client.cookies.get("session").startswith("d1_")
    assert demo.json()["business_date"] == "2026-11-26"
    restored = client.get("/api/v1/session")
    assert restored.status_code == 200 and restored.json()["actor"]["id"] == "demo_e"
    assert restored.json()["business_date"] == "2026-11-26"
    assert restored.json()["time_zone"] == "Europe/Moscow"
    current = client.cookies.get("session")
    legacy_demo = "d_" + secrets.token_urlsafe(32)
    demo_admin = create_engine(os.environ["DEMO_MIGRATION_DATABASE_URL"])
    try:
        with demo_admin.begin() as connection:
            connection.execute(
                text("""
                INSERT INTO sessions SELECT :legacy,actor_id,context_id,context_type,
                    created_at,expires_at,revoked_at FROM sessions WHERE id_hash=:current
            """),
                {
                    "legacy": hashlib.sha256(legacy_demo.encode()).hexdigest(),
                    "current": hashlib.sha256(current.encode()).hexdigest(),
                },
            )
        client.cookies.clear()
        client.cookies.set("session", legacy_demo)
        assert client.get("/api/v1/session").status_code == 401
    finally:
        with demo_admin.begin() as connection:
            connection.execute(
                text("DELETE FROM sessions WHERE id_hash=:id"),
                {"id": hashlib.sha256(legacy_demo.encode()).hexdigest()},
            )
        demo_admin.dispose()
        client.cookies.clear()
        client.cookies.set("session", current, domain="testserver.local", path="/")

    maximum_page = client.get("/api/v1/demo/personas?limit=200")
    assert maximum_page.status_code == 200
    for invalid in ("0", "201", "not-a-number"):
        response = client.get(f"/api/v1/demo/personas?limit={invalid}")
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "BAD_REQUEST"
    invalid_cursor = client.get("/api/v1/demo/personas?cursor=missing")
    assert invalid_cursor.status_code == 400
    ordinary_login = client.post(
        "/api/v1/session",
        json={"login": ordinary_email, "password": ordinary_password},
    )
    assert ordinary_login.status_code == 200
    assert ordinary_login.json()["actor"]["id"] == ordinary_user_id
    assert client.cookies.get("session").startswith("l1_")
    bearer = client.get("/api/v1/session", headers={"Authorization": "Bearer unsupported"})
    assert bearer.status_code == 401
    unknown_persona = client.post("/api/v1/demo/session", json={"persona_id": "unknown"})
    ordinary_account = client.post("/api/v1/demo/session", json={"persona_id": ordinary_user_id})
    assert unknown_persona.status_code == 404
    assert ordinary_account.status_code == 404


def test_pending_blocked_and_expired_sessions_are_refused(access_client):
    client, email, password, user_id = access_client
    admin_url = os.environ["MIGRATION_DATABASE_URL"]
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    try:
        with admin_engine.begin() as connection:
            connection.execute(
                text("UPDATE users SET status='pending_approval' WHERE id=:id"), {"id": user_id}
            )
        pending = client.post("/api/v1/session", json={"login": email, "password": password})
        assert pending.status_code == 401

        with admin_engine.begin() as connection:
            connection.execute(
                text("UPDATE users SET status='blocked' WHERE id=:id"), {"id": user_id}
            )
        blocked = client.post("/api/v1/session", json={"login": email, "password": password})
        assert blocked.status_code == 401

        with admin_engine.begin() as connection:
            connection.execute(
                text("UPDATE users SET status='active' WHERE id=:id"), {"id": user_id}
            )
        login = client.post("/api/v1/session", json={"login": email, "password": password})
        assert login.status_code == 200
        opaque_id = client.cookies.get("session")
        session_hash = hashlib.sha256(opaque_id.encode()).hexdigest()
        with admin_engine.begin() as connection:
            connection.execute(
                text("""UPDATE sessions
                    SET created_at=now() - interval '2 seconds',
                        expires_at=now() - interval '1 second'
                    WHERE id_hash=:hash"""),
                {"hash": session_hash},
            )
        expired = client.get("/api/v1/session")
        assert expired.status_code == 401
        assert expired.json()["error"]["code"] == "UNAUTHENTICATED"
    finally:
        admin_engine.dispose()


def test_expired_delegation_is_denied_then_session_recovers_to_own_context(access_client):
    client, email, password, actor_id = access_client
    admin_engine = create_engine(os.environ["MIGRATION_DATABASE_URL"], pool_pre_ping=True)
    suffix = secrets.token_hex(5)
    principal_id, assignment_id = f"principal_{suffix}", f"principal_asg_{suffix}"
    substitution_id, scope_id = f"sub_{suffix}", f"org_{suffix}"
    principal_email = f"{principal_id}@example.invalid"
    try:
        with admin_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO access_scopes(kind,id,label) "
                    "VALUES ('organization',:id,'Test org')"
                ),
                {"id": scope_id},
            )
            connection.execute(
                text("""INSERT INTO users(id,full_name,work_email,normalized_email,status)
                VALUES (:id,'Synthetic Principal',:email,:email,'active')"""),
                {"id": principal_id, "email": principal_email},
            )
            connection.execute(
                text("""INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,valid_from)
                VALUES (:id,:user,'M','organization',:scope,'2020-01-01')"""),
                {"id": assignment_id, "user": principal_id, "scope": scope_id},
            )
            connection.execute(
                text("""INSERT INTO substitutions(id,from_assignment_id,to_user_id,
                principal_user_id,role,scope_kind,scope_id,start_date,end_date)
                VALUES (:id,:assignment,:actor,:principal,'M','organization',:scope,
                CURRENT_DATE,CURRENT_DATE)"""),
                {
                    "id": substitution_id,
                    "assignment": assignment_id,
                    "actor": actor_id,
                    "principal": principal_id,
                    "scope": scope_id,
                },
            )
        login = client.post("/api/v1/session", json={"login": email, "password": password})
        delegation = next(
            context for context in login.json()["contexts"] if context.get("delegation_id")
        )
        token = login.json()["csrf_token"]
        selected = client.put(
            "/api/v1/session/context",
            json={"context_id": delegation["id"]},
            headers={"X-CSRF-Token": token},
        )
        assert selected.status_code == 200
        assert selected.json()["active_context"]["delegation_id"] == substitution_id
        assert selected.json()["menu_keys"] == [
            "my_day",
            "organization",
            "branches",
            "meters",
            "resources",
        ]
        assert selected.json()["capabilities"] == [
            "session.read",
            "GET /branches",
            "GET /equipment",
            "GET /readings",
        ]
        with admin_engine.begin() as connection:
            connection.execute(
                text("UPDATE substitutions SET status='revoked',revoked_at=now() WHERE id=:id"),
                {"id": substitution_id},
            )
        protected = client.put(
            "/api/v1/session/context",
            json={"context_id": selected.json()["active_context"]["id"]},
            headers={"X-CSRF-Token": token},
        )
        assert protected.status_code == 403
        assert protected.json()["error"]["code"] == "CONTEXT_EXPIRED"
        denied_read = client.get("/test/protected")
        assert denied_read.status_code == 403
        assert denied_read.json()["error"]["code"] == "CONTEXT_EXPIRED"
        session_hash = hashlib.sha256(client.cookies.get("session").encode()).hexdigest()
        with admin_engine.connect() as connection:
            context_id = connection.scalar(
                text("SELECT context_id FROM sessions WHERE id_hash=:id"), {"id": session_hash}
            )
            assert context_id == substitution_id
        recovered = client.get("/api/v1/session")
        assert recovered.status_code == 200
        assert recovered.json()["active_context"]["id"].startswith("a:")
        assert not any(context.get("delegation_id") for context in recovered.json()["contexts"])
        own_assignment = recovered.json()["active_context"]["id"].split(":", 1)[1]
        with admin_engine.begin() as connection:
            context_id = connection.scalar(
                text("SELECT context_id FROM sessions WHERE id_hash=:id"), {"id": session_hash}
            )
            assert context_id == own_assignment
            connection.execute(
                text("UPDATE assignments SET status='inactive' WHERE id=:id"),
                {"id": own_assignment},
            )
        lost = client.get("/api/v1/session")
        assert lost.status_code == 403
        assert lost.json()["error"]["code"] == "CONTEXT_EXPIRED"
        logout = client.post("/api/v1/session/logout", headers={"X-CSRF-Token": token})
        assert logout.status_code == 204 and not logout.content
        assert client.get("/api/v1/session").status_code == 401
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM substitutions WHERE id=:id"), {"id": substitution_id}
            )
            connection.execute(text("DELETE FROM assignments WHERE id=:id"), {"id": assignment_id})
            connection.execute(text("DELETE FROM users WHERE id=:id"), {"id": principal_id})
            connection.execute(
                text("DELETE FROM access_scopes WHERE kind='organization' AND id=:id"),
                {"id": scope_id},
            )
        admin_engine.dispose()


def test_g2r1_e_session_resources_menu_and_readings_capability(access_client, monkeypatch) -> None:
    monkeypatch.setenv("DEMO_MODE", "false")
    client, email, password, _ = access_client
    login = client.post("/api/v1/session", json={"login": email, "password": password})
    assert login.status_code == 200, login.text
    session = login.json()
    assert session["active_context"]["role"] == "E"
    assert session["menu_keys"] == [
        "my_day",
        "branch",
        "branches",
        "meters",
        "resources",
    ]
    assert session["capabilities"] == [
        "session.read",
        "GET /branches",
        "GET /equipment",
        "GET /readings",
        "POST /readings",
    ]
    assert client.get("/api/v1/session").json() == session

    switched = client.put(
        "/api/v1/session/context",
        json={"context_id": session["active_context"]["id"]},
        headers={"X-CSRF-Token": session["csrf_token"]},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["active_context"]["role"] == "E"
    assert switched.json()["menu_keys"] == [
        "my_day",
        "branch",
        "branches",
        "meters",
        "resources",
    ]
    assert switched.json()["capabilities"] == [
        "session.read",
        "GET /branches",
        "GET /equipment",
        "GET /readings",
        "POST /readings",
    ]
