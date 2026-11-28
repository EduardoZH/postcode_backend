"""PostgreSQL 16 integration tests for B08: photos, attendance, comfort and profile."""

from __future__ import annotations

import io
import os
import secrets
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event, text

from app.main import create_app

PASSWORD = "SecretPass123!"
CSRF_KEY = "synthetic-b08-csrf-key-0123456789"
BUSINESS_TODAY = datetime.now(ZoneInfo("Europe/Moscow")).date()


def _month(offset: int) -> str:
    year = BUSINESS_TODAY.year
    month = BUSINESS_TODAY.month + offset
    while month < 1:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    return f"{year:04d}-{month:02d}"


@pytest.fixture
def b08_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CSRF_HMAC_KEY", CSRF_KEY)
    monkeypatch.setenv("FILE_STORAGE_DIR", str(tmp_path / "files"))
    app_url = os.environ.get("DATABASE_URL")
    admin_url = os.environ.get("MIGRATION_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.fail("DATABASE_URL and MIGRATION_DATABASE_URL are required")
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    app_engine = create_engine(app_url, pool_pre_ping=True)
    suf = secrets.token_hex(4)

    reg1 = 9100 + int(suf[:3], 16) % 700
    reg2 = reg1 + 1
    org_id, zone_id = f"org_{suf}", f"zone_{suf}"
    o1, o2, foreign, o_closed = (f"o{tag}_{suf}" for tag in (1, 2, 3, 4))
    users = {
        "e": f"ue_{suf}",
        "m": f"um_{suf}",
        "z": f"uz_{suf}",
        "r": f"ur_{suf}",
        "a": f"ua_{suf}",
        "e2": f"ue2_{suf}",
        "m2": f"um2_{suf}",
        "multi": f"umulti_{suf}",
        "foreign": f"uf_{suf}",
    }
    from argon2 import PasswordHasher

    pw_hash = PasswordHasher().hash(PASSWORD)
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO regions(region_code,name,center_city) "
                "VALUES (:r,'R1','C1'),(:r2,'R2','C2')"
            ),
            {"r": reg1, "r2": reg2},
        )
        conn.execute(text("INSERT INTO organizations(id,name) VALUES (:id,'Org')"), {"id": org_id})
        conn.execute(
            text("INSERT INTO service_zones(id,name) VALUES (:id,'Zone')"), {"id": zone_id}
        )
        for office_id, code, region, org, zone, status in (
            (o1, f"C1-{suf}", reg1, org_id, zone_id, "active"),
            (o2, f"C2-{suf}", reg1, org_id, zone_id, "active"),
            (foreign, f"CF-{suf}", reg2, None, None, "active"),
            (o_closed, f"CC-{suf}", reg1, org_id, zone_id, "closed"),
        ):
            conn.execute(
                text("""
                    INSERT INTO offices(office_id, code, name, region_code, organization_id,
                      zone_id, type_id, status)
                    VALUES (:id, :code, :code, :region, :org, :zone, 'standard', :status)
                """),
                {
                    "id": office_id,
                    "code": code,
                    "region": region,
                    "org": org,
                    "zone": zone,
                    "status": status,
                },
            )
        for kind, ident, label in (
            ("region", str(reg1), f"R1-{suf}"),
            ("region", str(reg2), f"R2-{suf}"),
            ("organization", org_id, f"Org {suf}"),
            ("zone", zone_id, f"Zone {suf}"),
            ("branch", o1, o1),
            ("branch", o2, o2),
            ("branch", foreign, foreign),
            ("branch", o_closed, o_closed),
            ("network", "net", "Network"),
        ):
            conn.execute(
                text(
                    "INSERT INTO access_scopes(kind,id,label) VALUES (:kind,:id,:label) "
                    "ON CONFLICT (kind,id) DO NOTHING"
                ),
                {"kind": kind, "id": ident, "label": label},
            )
        for user_id in users.values():
            conn.execute(
                text("""
                    INSERT INTO users(id, full_name, work_email, normalized_email,
                      password_hash, status)
                    VALUES (:id, :name, :mail, :mail, :pw, 'active')
                """),
                {
                    "id": user_id,
                    "name": f"User {user_id}",
                    "mail": f"{user_id}@example.invalid",
                    "pw": pw_hash,
                },
            )
        assignments = [
            (f"asg_e_{suf}", users["e"], "E", "branch", o1),
            (f"asg_m_{suf}", users["m"], "M", "organization", org_id),
            (f"asg_z_{suf}", users["z"], "Z", "zone", zone_id),
            (f"asg_r_{suf}", users["r"], "R", "region", str(reg1)),
            (f"asg_a_{suf}", users["a"], "A", "network", "net"),
            (f"asg_e2_{suf}", users["e2"], "E", "branch", o2),
            (f"asg_m2_{suf}", users["m2"], "M", "organization", org_id),
            (f"asg_multi1_{suf}", users["multi"], "E", "branch", o1),
            (f"asg_multi2_{suf}", users["multi"], "E", "branch", o2),
            (f"asg_f_{suf}", users["foreign"], "E", "branch", foreign),
        ]
        for assignment_id, user_id, role, kind, ident in assignments:
            conn.execute(
                text("""
                    INSERT INTO assignments(id, user_id, role, scope_kind, scope_id, status)
                    VALUES (:id, :user, :role, :kind, :scope, 'active')
                """),
                {
                    "id": assignment_id,
                    "user": user_id,
                    "role": role,
                    "kind": kind,
                    "scope": ident,
                },
            )
        # A substitution lets the actor edit their own profile while acting as u_e.
        conn.execute(
            text("""
                INSERT INTO substitutions(id, from_assignment_id, to_user_id, principal_user_id,
                  role, scope_kind, scope_id, start_date, end_date, status)
                VALUES (:id, :from, :to, :principal, 'E', 'branch', :scope,
                  :start, :end, 'active')
            """),
            {
                "id": f"sub_{suf}",
                "from": f"asg_e_{suf}",
                "to": users["e2"],
                "principal": users["e"],
                "scope": o1,
                "start": BUSINESS_TODAY.replace(day=1),
                "end": date(BUSINESS_TODAY.year + 1, 1, 1),
            },
        )

    environment = {
        "admin": admin_engine,
        "app_engine": app_engine,
        "suffix": suf,
        "reg1": reg1,
        "reg2": reg2,
        "org_id": org_id,
        "zone_id": zone_id,
        "o1": o1,
        "o2": o2,
        "foreign": foreign,
        "o_closed": o_closed,
        "users": users,
        "emails": {key: f"{value}@example.invalid" for key, value in users.items()},
        "substitution_id": f"sub_{suf}",
        "storage": tmp_path / "files",
    }
    try:
        with TestClient(create_app()) as client:
            environment["client"] = client
            yield environment
    finally:
        with admin_engine.begin() as conn:
            conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
            conn.execute(
                text("DELETE FROM audit_events WHERE actor_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            conn.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))
            conn.execute(
                text("DELETE FROM idempotency_records WHERE actor_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            conn.execute(
                text("DELETE FROM sessions WHERE actor_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            conn.execute(
                text("""
                    DELETE FROM attachment_links WHERE parent_type = 'branch'
                      AND parent_id IN (:o1,:o2,:o3,:o4)
                """),
                {"o1": o1, "o2": o2, "o3": foreign, "o4": o_closed},
            )
            conn.execute(
                text("""
                    DELETE FROM attachments WHERE office_id IN (:o1,:o2,:o3,:o4)
                """),
                {"o1": o1, "o2": o2, "o3": foreign, "o4": o_closed},
            )
            for table in ("visitor_counts", "comfort_reports", "reading_periods"):
                conn.execute(
                    text(f"DELETE FROM {table} WHERE office_id IN (:o1,:o2,:o3,:o4)"),
                    {"o1": o1, "o2": o2, "o3": foreign, "o4": o_closed},
                )
            conn.execute(
                text("DELETE FROM substitutions WHERE id = :id"),
                {"id": f"sub_{suf}"},
            )
            conn.execute(
                text("DELETE FROM assignments WHERE user_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            conn.execute(
                text("DELETE FROM offices WHERE office_id IN (:o1,:o2,:o3,:o4)"),
                {"o1": o1, "o2": o2, "o3": foreign, "o4": o_closed},
            )
            conn.execute(
                text("DELETE FROM users WHERE id = ANY(:uids)"), {"uids": list(users.values())}
            )
            conn.execute(
                text("DELETE FROM access_scopes WHERE id IN (:o1,:o2,:o3,:o4,:org,:zone,:r1,:r2)"),
                {
                    "o1": o1,
                    "o2": o2,
                    "o3": foreign,
                    "o4": o_closed,
                    "org": org_id,
                    "zone": zone_id,
                    "r1": str(reg1),
                    "r2": str(reg2),
                },
            )
            conn.execute(
                text("DELETE FROM regions WHERE region_code IN (:r1,:r2)"),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(text("DELETE FROM service_zones WHERE id = :id"), {"id": zone_id})
            conn.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": org_id})
        admin_engine.dispose()
        app_engine.dispose()


def _login(client: TestClient, email: str) -> str:
    response = client.post("/api/v1/session", json={"login": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def _csrf(client: TestClient, env: dict, key: str = "e") -> str:
    return _login(client, env["emails"][key])


def _idem() -> str:
    return str(uuid.uuid4())


def _code(response) -> str:
    return response.json()["error"]["code"]


def _image(fmt: str, color=(255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, fmt)
    return buffer.getvalue()


def _upload(
    client: TestClient,
    csrf: str,
    *,
    purpose: str,
    branch_id: str,
    data: bytes,
    filename: str = "photo.png",
    content_type: str = "image/png",
    key: str | None = None,
):
    return client.post(
        "/api/v1/files",
        files={"file": (filename, data, content_type)},
        data={"purpose": purpose, "branch_id": branch_id},
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": key or _idem()},
    )


def _audit_count(admin, entity_type: str, entity_id: str) -> int:
    with admin.connect() as db:
        return db.scalar(
            text("SELECT count(*) FROM audit_events WHERE entity_type = :type AND entity_id = :id"),
            {"type": entity_type, "id": entity_id},
        )


def test_b08_profile_etag_duplicate_and_concurrent_versions(b08_env) -> None:
    client: TestClient = b08_env["client"]
    admin = b08_env["admin"]

    assert client.get("/api/v1/me").status_code == 401
    csrf = _csrf(client, b08_env, "e")
    me = client.get("/api/v1/me")
    assert me.status_code == 200, me.text
    assert me.headers["etag"] == '"1"'
    assert me.json()["position"] == ""
    assert me.json()["notifications_enabled"] is True

    no_csrf = client.patch("/api/v1/me", json={"position": "x"}, headers={"If-Match": '"1"'})
    assert no_csrf.status_code == 403
    assert _code(no_csrf) == "CSRF_INVALID"
    missing_match = client.patch(
        "/api/v1/me", json={"position": "x"}, headers={"X-CSRF-Token": csrf}
    )
    assert missing_match.status_code == 428
    assert (
        client.patch(
            "/api/v1/me",
            json={"position": "x"},
            headers={"X-CSRF-Token": csrf, "If-Match": '"9"'},
        ).status_code
        == 412
    )
    for payload in (
        {"full_name": "  "},
        {"work_email": "not-an-email"},
        {"notifications_enabled": None},
        {},
        {"status": "blocked"},
    ):
        response = client.patch(
            "/api/v1/me",
            json=payload,
            headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
        )
        assert response.status_code == 422, (payload, response.text)

    changed = client.patch(
        "/api/v1/me",
        json={"position": "Инженер", "notifications_enabled": False},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert changed.status_code == 200, changed.text
    assert changed.headers["etag"] == '"2"'
    assert changed.json()["version"] == 2
    assert changed.json()["position"] == "Инженер"
    assert changed.json()["notifications_enabled"] is False

    duplicate = client.patch(
        "/api/v1/me",
        json={"work_email": b08_env["emails"]["m"]},
        headers={"X-CSRF-Token": csrf, "If-Match": '"2"'},
    )
    assert duplicate.status_code == 409, duplicate.text
    assert _code(duplicate) == "DUPLICATE"
    with admin.connect() as db:
        row = (
            db.execute(
                text("SELECT work_email, status, password_hash FROM users WHERE id = :id"),
                {"id": b08_env["users"]["e"]},
            )
            .mappings()
            .one()
        )
    assert row["work_email"] == b08_env["emails"]["e"]
    assert row["status"] == "active"
    assert row["password_hash"] is not None

    # Two clients with the same version: exactly one change wins.
    first = TestClient(create_app())
    second = TestClient(create_app())
    first.__enter__()
    second.__enter__()
    try:
        csrf_first = _csrf(first, b08_env, "e")
        csrf_second = _csrf(second, b08_env, "e")
        barrier = threading.Barrier(2)

        def patch_position(cli: TestClient, token: str, value: str):
            barrier.wait(timeout=10)
            return cli.patch(
                "/api/v1/me",
                json={"position": value},
                headers={"X-CSRF-Token": token, "If-Match": '"2"'},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                future.result(timeout=30)
                for future in (
                    pool.submit(patch_position, first, csrf_first, "first"),
                    pool.submit(patch_position, second, csrf_second, "second"),
                )
            ]
    finally:
        first.__exit__(None, None, None)
        second.__exit__(None, None, None)
    assert sorted(response.status_code for response in outcomes) == [200, 412]
    final = client.get("/api/v1/me")
    assert final.json()["version"] == 3
    assert final.json()["position"] in {"first", "second"}


def test_b08_attendance_preconditions_periods_and_races(b08_env) -> None:
    client: TestClient = b08_env["client"]
    admin = b08_env["admin"]
    o1 = b08_env["o1"]
    month = _month(-1)

    assert client.get(f"/api/v1/branches/{o1}/attendance?month={month}").status_code == 401
    _csrf(client, b08_env, "e")
    empty = client.get(f"/api/v1/branches/{o1}/attendance?month={month}")
    assert empty.status_code == 200
    assert empty.json() == {"month": month, "record": None}
    assert (
        client.get(f"/api/v1/branches/{b08_env['foreign']}/attendance?month={month}").status_code
        == 404
    )
    _csrf(client, b08_env, "a")
    assert (
        client.get(f"/api/v1/branches/{o1}/attendance?month={month}").status_code == 404
    )  # A has no business scope
    assert client.get(f"/api/v1/branches/{o1}/attendance?month=2026-13").status_code == 400

    csrf_e = _csrf(client, b08_env, "e")
    missing = client.put(
        f"/api/v1/branches/{o1}/attendance/{month}",
        json={"visitor_count": 10, "reason": "first"},
        headers={"X-CSRF-Token": csrf_e},
    )
    assert missing.status_code == 428
    assert (
        client.put(
            f"/api/v1/branches/{o1}/attendance/{month}",
            json={"visitor_count": 10, "reason": "first"},
            headers={"X-CSRF-Token": csrf_e, "If-Match": '"1"'},
        ).status_code
        == 412
    )
    created = client.put(
        f"/api/v1/branches/{o1}/attendance/{month}",
        json={"visitor_count": 10, "reason": "first"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["version"] == 1
    assert created.json()["visitor_count"] == 10
    assert created.json()["author_id"] == b08_env["users"]["e"]
    assert created.json()["allowed_actions"] == ["PUT /branches/{id}/attendance/{month}"]
    assert (
        client.put(
            f"/api/v1/branches/{o1}/attendance/{month}",
            json={"visitor_count": 11, "reason": "duplicate"},
            headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
        ).status_code
        == 412
    )
    updated = client.put(
        f"/api/v1/branches/{o1}/attendance/{month}",
        json={"visitor_count": 12, "reason": "second"},
        headers={"X-CSRF-Token": csrf_e, "If-Match": '"1"'},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2
    assert updated.json()["visitor_count"] == 12
    assert (
        client.put(
            f"/api/v1/branches/{o1}/attendance/{month}",
            json={"visitor_count": 13, "reason": "stale"},
            headers={"X-CSRF-Token": csrf_e, "If-Match": '"1"'},
        ).status_code
        == 412
    )
    for payload in (
        {"visitor_count": -1, "reason": "bad"},
        {"visitor_count": 1, "reason": "  "},
        {"visitor_count": 1.5, "reason": "bad"},
    ):
        assert (
            client.put(
                f"/api/v1/branches/{o1}/attendance/{month}",
                json=payload,
                headers={"X-CSRF-Token": csrf_e, "If-Match": '"2"'},
            ).status_code
            == 422
        )
    assert (
        client.put(
            f"/api/v1/branches/{o1}/attendance/{_month(2)}",
            json={"visitor_count": 1, "reason": "future"},
            headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
        ).status_code
        == 422
    )
    csrf_m = _csrf(client, b08_env, "m")
    assert (
        client.put(
            f"/api/v1/branches/{o1}/attendance/{month}",
            json={"visitor_count": 1, "reason": "m"},
            headers={"X-CSRF-Token": csrf_m, "If-Match": '"2"'},
        ).status_code
        == 403
    )
    csrf_e = _csrf(client, b08_env, "e")
    assert (
        client.put(
            f"/api/v1/branches/{b08_env['o2']}/attendance/{month}",
            json={"visitor_count": 1, "reason": "other"},
            headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
        ).status_code
        == 404
    )
    _csrf(client, b08_env, "z")
    visible = client.get(f"/api/v1/branches/{o1}/attendance?month={month}")
    assert visible.status_code == 200
    assert visible.json()["record"]["visitor_count"] == 12
    assert visible.json()["record"]["allowed_actions"] == []

    # A closed period blocks writes, including the first creation, but keeps history.
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO reading_periods(id, office_id, month, status, version)
                VALUES (:id, :office, :month, 'closed', 2)
            """),
            {
                "id": f"rp_{b08_env['suffix']}_{month}",
                "office": o1,
                "month": date.fromisoformat(f"{month}-01"),
            },
        )
    history = client.get(f"/api/v1/branches/{o1}/attendance?month={month}")
    assert history.status_code == 200
    assert history.json()["record"]["visitor_count"] == 12
    assert history.json()["record"]["allowed_actions"] == []
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO reading_periods(id, office_id, month, status, version)
                VALUES (:id, :office, :month, 'closed', 2)
            """),
            {
                "id": f"rp_first_{b08_env['suffix']}",
                "office": o1,
                "month": date.fromisoformat(f"{_month(-6)}-01"),
            },
        )
    csrf_e = _csrf(client, b08_env, "e")
    closed_first = client.put(
        f"/api/v1/branches/{o1}/attendance/{_month(-6)}",
        json={"visitor_count": 1, "reason": "closed first"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert closed_first.status_code == 409
    assert _code(closed_first) == "PERIOD_CLOSED"
    closed_write = client.put(
        f"/api/v1/branches/{o1}/attendance/{month}",
        json={"visitor_count": 14, "reason": "closed"},
        headers={"X-CSRF-Token": csrf_e, "If-Match": '"2"'},
    )
    assert closed_write.status_code == 409
    assert _code(closed_write) == "PERIOD_CLOSED"
    closed_new = client.put(
        f"/api/v1/branches/{o1}/attendance/{_month(-3)}",
        json={"visitor_count": 1, "reason": "closed new"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert closed_new.status_code == 200  # open by absence for this other month

    # Two concurrent creates: one row and one audit entry.
    race_month = _month(-4)
    clients = [TestClient(create_app()), TestClient(create_app())]
    for cli in clients:
        cli.__enter__()
    try:
        tokens = [_csrf(cli, b08_env, "e") for cli in clients]
        barrier = threading.Barrier(2)

        def create(cli: TestClient, token: str, count: int):
            barrier.wait(timeout=10)
            return cli.put(
                f"/api/v1/branches/{o1}/attendance/{race_month}",
                json={"visitor_count": count, "reason": "race"},
                headers={"X-CSRF-Token": token, "If-None-Match": "*"},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                future.result(timeout=30)
                for future in (
                    pool.submit(create, clients[0], tokens[0], 1),
                    pool.submit(create, clients[1], tokens[1], 2),
                )
            ]
    finally:
        for cli in clients:
            cli.__exit__(None, None, None)
    assert sorted(response.status_code for response in outcomes) == [200, 412]
    with admin.connect() as db:
        rows = db.scalar(
            text(
                "SELECT count(*) FROM visitor_counts WHERE office_id = :office AND month = :month"
            ),
            {"office": o1, "month": date.fromisoformat(f"{race_month}-01")},
        )
        assert rows == 1
        record = (
            db.execute(
                text("SELECT id FROM visitor_counts WHERE office_id = :office AND month = :month"),
                {"office": o1, "month": date.fromisoformat(f"{race_month}-01")},
            )
            .mappings()
            .one()
        )
    assert _audit_count(admin, "attendance", record["id"]) == 1

    # Two updates of one version: one wins and the audit stays consistent.
    update_month = _month(-5)
    base = client.put(
        f"/api/v1/branches/{o1}/attendance/{update_month}",
        json={"visitor_count": 5, "reason": "base"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert base.status_code == 200, base.text
    clients = [TestClient(create_app()), TestClient(create_app())]
    for cli in clients:
        cli.__enter__()
    try:
        tokens = [_csrf(cli, b08_env, "e") for cli in clients]
        barrier = threading.Barrier(2)

        def update(cli: TestClient, token: str, count: int):
            barrier.wait(timeout=10)
            return cli.put(
                f"/api/v1/branches/{o1}/attendance/{update_month}",
                json={"visitor_count": count, "reason": "race update"},
                headers={"X-CSRF-Token": token, "If-Match": '"1"'},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                future.result(timeout=30)
                for future in (
                    pool.submit(update, clients[0], tokens[0], 6),
                    pool.submit(update, clients[1], tokens[1], 7),
                )
            ]
    finally:
        for cli in clients:
            cli.__exit__(None, None, None)
    assert sorted(response.status_code for response in outcomes) == [200, 412]
    with admin.connect() as db:
        final = (
            db.execute(
                text("""
                    SELECT id, version, count, source FROM visitor_counts
                    WHERE office_id = :office AND month = :month
                """),
                {"office": o1, "month": date.fromisoformat(f"{update_month}-01")},
            )
            .mappings()
            .one()
        )
    assert final["version"] == 2
    assert final["count"] in {6, 7}
    assert final["source"] == "api"
    assert _audit_count(admin, "attendance", final["id"]) == 2


def test_b08_comfort_idempotency_cursor_and_scope(b08_env) -> None:
    client: TestClient = b08_env["client"]
    admin = b08_env["admin"]
    o1 = b08_env["o1"]
    month = _month(-1)
    year, month_no = (int(part) for part in month.split("-"))

    assert client.get(f"/api/v1/branches/{o1}/comfort?month={month}").status_code == 401
    csrf_e = _csrf(client, b08_env, "e")
    without_key = client.post(
        f"/api/v1/branches/{o1}/comfort",
        json={"observed_on": f"{month}-07", "temperature_c": "21.50"},
        headers={"X-CSRF-Token": csrf_e},
    )
    assert without_key.status_code == 428
    future = client.post(
        f"/api/v1/branches/{o1}/comfort",
        json={
            "observed_on": (BUSINESS_TODAY + timedelta(days=1)).isoformat(),
            "temperature_c": "21",
        },
        headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": _idem()},
    )
    assert future.status_code in {422}
    for temperature in ("NaN", "Infinity", "1e3", ""):
        response = client.post(
            f"/api/v1/branches/{o1}/comfort",
            json={"observed_on": f"{month}-07", "temperature_c": temperature},
            headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": _idem()},
        )
        assert response.status_code == 422, (temperature, response.text)
    assert (
        client.post(
            f"/api/v1/branches/{o1}/comfort",
            json={"observed_on": f"{month}-07", "temperature_c": "21", "complaint": "  "},
            headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": _idem()},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/branches/{o1}/comfort",
            json={"observed_on": f"{month}-07", "temperature_c": "21", "extra": 1},
            headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": _idem()},
        ).status_code
        == 422
    )

    key = _idem()
    body = {
        "observed_on": f"{month}-07",
        "temperature_c": "21.50",
        "complaint": "жарко",
    }
    created = client.post(
        f"/api/v1/branches/{o1}/comfort",
        json=body,
        headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": key},
    )
    assert created.status_code == 201, created.text
    first_id = created.json()["id"]
    assert created.json()["temperature_c"] == "21.50"
    assert created.json()["complaint"] == "жарко"
    assert created.json()["author_id"] == b08_env["users"]["e"]
    assert created.json()["allowed_actions"] == []
    replay = client.post(
        f"/api/v1/branches/{o1}/comfort",
        json=body,
        headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": key},
    )
    assert replay.status_code == 201
    assert replay.json() == created.json()
    conflict = client.post(
        f"/api/v1/branches/{o1}/comfort",
        json={**body, "complaint": "холодно"},
        headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": key},
    )
    assert conflict.status_code == 409
    assert _code(conflict) == "IDEMPOTENCY_CONFLICT"
    with admin.connect() as db:
        rows = db.scalar(
            text(
                "SELECT count(*) FROM comfort_reports "
                "WHERE office_id = :office AND observed_on = :day"
            ),
            {"office": o1, "day": date(year, month_no, 7)},
        )
    assert rows == 1
    assert _audit_count(admin, "comfort", first_id) == 1

    for day, temperature in ((3, "20.00"), (5, "22.25")):
        response = client.post(
            f"/api/v1/branches/{o1}/comfort",
            json={"observed_on": f"{month}-{day:02d}", "temperature_c": temperature},
            headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": _idem()},
        )
        assert response.status_code == 201, response.text

    page = client.get(f"/api/v1/branches/{o1}/comfort?month={month}&limit=2")
    assert page.status_code == 200, page.text
    items = page.json()["items"]
    assert len(items) == 2
    assert [item["observed_on"] for item in items] == [f"{month}-03", f"{month}-05"]
    assert page.json()["next_cursor"]
    assert (
        client.get(
            f"/api/v1/branches/{o1}/comfort?month={month}&limit=2&cursor={page.json()['next_cursor']}"
        ).json()["items"][0]["observed_on"]
        == f"{month}-07"
    )
    assert (
        client.get(
            f"/api/v1/branches/{o1}/comfort?month={_month(-2)}&limit=2&cursor={page.json()['next_cursor']}"
        ).status_code
        == 400
    )
    # Cursors are bound to the context, so another role cannot reuse this page token.
    _csrf(client, b08_env, "z")
    assert (
        client.get(
            f"/api/v1/branches/{o1}/comfort?month={month}&limit=2&cursor={page.json()['next_cursor']}"
        ).status_code
        == 400
    )
    assert client.get(f"/api/v1/branches/{o1}/comfort?month={month}").status_code == 200
    _csrf(client, b08_env, "m")
    assert client.get(f"/api/v1/branches/{o1}/comfort?month={month}").status_code == 200
    assert (
        client.get(f"/api/v1/branches/{b08_env['foreign']}/comfort?month={month}").status_code
        == 404
    )
    _csrf(client, b08_env, "a")
    assert client.get(f"/api/v1/branches/{o1}/comfort?month={month}").status_code == 404
    _csrf(client, b08_env, "m")
    assert (
        client.post(
            f"/api/v1/branches/{o1}/comfort",
            json={"observed_on": f"{month}-09", "temperature_c": "21"},
            headers={
                "X-CSRF-Token": _login(client, b08_env["emails"]["m"]),
                "Idempotency-Key": _idem(),
            },
        ).status_code
        == 403
    )
    csrf_e = _csrf(client, b08_env, "e")
    assert (
        client.post(
            f"/api/v1/branches/{b08_env['o2']}/comfort",
            json={"observed_on": f"{month}-09", "temperature_c": "21"},
            headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": _idem()},
        ).status_code
        == 404
    )


def _branch_version(client: TestClient, branch_id: str) -> str:
    response = client.get(f"/api/v1/branches/{branch_id}")
    assert response.status_code == 200, response.text
    return response.headers["etag"]


def _bind(client: TestClient, csrf: str, branch_id: str, photo_id, version: str):
    return client.patch(
        f"/api/v1/branches/{branch_id}",
        json={"photo_id": photo_id, "reason": "bind photo"},
        headers={"X-CSRF-Token": csrf, "If-Match": version},
    )


def _upload_as(
    client: TestClient, env: dict, role: str, purpose: str, branch_id: str, data: bytes, **kwargs
):
    return _upload(
        client,
        _csrf(client, env, role),
        purpose=purpose,
        branch_id=branch_id,
        data=data,
        **kwargs,
    )


def _bind_as(client: TestClient, env: dict, role: str, branch_id: str, photo_id, version: str):
    return _bind(client, _csrf(client, env, role), branch_id, photo_id, version)


def test_b08_files_upload_bind_replace_history_and_restart(b08_env) -> None:
    client: TestClient = b08_env["client"]
    admin = b08_env["admin"]
    o1 = b08_env["o1"]
    o2 = b08_env["o2"]
    foreign = b08_env["foreign"]
    closed = b08_env["o_closed"]
    png = _image("PNG")
    jpeg = _image("JPEG", (0, 255, 0))
    webp = _image("WEBP", (0, 0, 255))
    other_png = _image("PNG", (0, 0, 255))

    unauth = client.post("/api/v1/files", files={"file": ("a.png", png, "image/png")})
    assert unauth.status_code == 401

    csrf_m = _csrf(client, b08_env, "m")
    without_key = client.post(
        "/api/v1/files",
        files={"file": ("a.png", png, "image/png")},
        data={"purpose": "branch_photo", "branch_id": o1},
        headers={"X-CSRF-Token": csrf_m},
    )
    assert without_key.status_code == 428
    for missing in ("file", "purpose", "branch_id"):
        files = {"file": ("a.png", png, "image/png")} if missing != "file" else {}
        data = {"purpose": "branch_photo", "branch_id": o1}
        if missing in data:
            data.pop(missing)
        response = client.post(
            "/api/v1/files",
            files=files,
            data=data,
            headers={"X-CSRF-Token": csrf_m, "Idempotency-Key": _idem()},
        )
        assert response.status_code == 422, (missing, response.text)
    assert _upload_as(client, b08_env, "m", "unknown", o1, png).status_code == 422
    assert (
        _upload(client, "wrong-csrf", purpose="branch_photo", branch_id=o1, data=png).status_code
        == 403
    )

    # Purpose permissions mirror the parent commands: branch M/R, readings E,
    # incidents E/M/Z, visits Z.
    assert _upload_as(client, b08_env, "e", "branch_photo", o1, png).status_code == 403
    assert _upload_as(client, b08_env, "e", "reading_photo", o1, png).status_code == 201
    assert _upload_as(client, b08_env, "z", "incident_photo", o1, png).status_code == 201
    assert _upload_as(client, b08_env, "e", "visit_proof", o1, png).status_code == 201
    assert _upload_as(client, b08_env, "z", "visit_proof", o1, png).status_code == 403
    assert _upload_as(client, b08_env, "r", "visit_proof", o1, png).status_code == 403
    assert (
        _upload_as(client, b08_env, "e", "visit_proof", b08_env["foreign"], png).status_code == 404
    )
    assert _upload_as(client, b08_env, "m", "reading_photo", o1, png).status_code == 403
    assert _upload_as(client, b08_env, "r", "branch_photo", o1, png).status_code == 201
    assert _upload_as(client, b08_env, "r", "branch_photo", foreign, png).status_code == 404
    assert _upload_as(client, b08_env, "m", "branch_photo", foreign, png).status_code == 404
    assert _upload_as(client, b08_env, "m", "branch_photo", closed, png).status_code == 409
    assert _upload_as(client, b08_env, "e", "reading_photo", o2, png).status_code == 404

    # Main upload, replay, declared format mismatch and size limit.
    csrf_m = _csrf(client, b08_env, "m")
    version = _branch_version(client, o1)
    key = _idem()
    uploaded = _upload(client, csrf_m, purpose="branch_photo", branch_id=o1, data=png, key=key)
    assert uploaded.status_code == 201, uploaded.text
    first = uploaded.json()
    assert first["filename"] == "photo.png"
    assert first["media_type"] == "image/png"
    assert first["size"] == len(png)
    assert first["expires_at"]
    replay = _upload(client, csrf_m, purpose="branch_photo", branch_id=o1, data=png, key=key)
    assert replay.status_code == 201
    assert replay.json() == first
    assert (
        _upload(
            client,
            csrf_m,
            purpose="branch_photo",
            branch_id=o1,
            data=other_png,
            filename="photo.png",
            key=key,
        ).status_code
        == 409
    )
    assert [path for path in b08_env["storage"].rglob("*") if path.is_file()]
    assert (
        _upload(
            client,
            csrf_m,
            purpose="branch_photo",
            branch_id=o1,
            data=png,
            filename="photo.jpg",
            content_type="image/jpeg",
        ).status_code
        == 415
    )
    assert (
        _upload(
            client, csrf_m, purpose="branch_photo", branch_id=o1, data=b"not an image"
        ).status_code
        == 415
    )
    assert (
        _upload_as(
            client,
            b08_env,
            "m",
            "branch_photo",
            o1,
            jpeg,
            filename="photo.jpg",
            content_type="image/jpeg",
        ).status_code
        == 201
    )
    assert (
        _upload_as(
            client,
            b08_env,
            "m",
            "branch_photo",
            o1,
            webp,
            filename="photo.webp",
            content_type="image/webp",
        ).status_code
        == 201
    )
    oversize = b"\x89PNG\r\n\x1a\n" + b"0" * (12 * 1024 * 1024)
    assert _upload_as(client, b08_env, "m", "branch_photo", o1, oversize).status_code == 413
    huge = client.post(
        "/api/v1/files",
        files={"file": ("a.png", png, "image/png")},
        data={"purpose": "branch_photo", "branch_id": o1, "padding": "x" * (13 * 1024 * 1024)},
        headers={"X-CSRF-Token": csrf_m, "Idempotency-Key": _idem()},
    )
    assert huge.status_code == 413
    assert _code(huge) == "FILE_TOO_LARGE"

    # Unlinked content belongs to its uploader in the original context only.
    assert client.get("/api/v1/files/missing/content").status_code == 404
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 200
    _csrf(client, b08_env, "e")
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 404
    _csrf(client, b08_env, "z")
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 404

    # Binding makes the parent scope decide visibility and the actual media type.
    bound = _bind_as(client, b08_env, "m", o1, first["id"], version)
    assert bound.status_code == 200, bound.text
    assert bound.json()["photo_id"] == first["id"]
    assert bound.headers["etag"] == '"2"'
    content = client.get(f"/api/v1/files/{first['id']}/content")
    assert content.status_code == 200
    assert content.headers["content-type"] == "image/png"
    assert content.content == png
    _csrf(client, b08_env, "e")
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 200
    _csrf(client, b08_env, "z")
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 200
    _csrf(client, b08_env, "foreign")
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 404

    # Invalid bindings leave no active link.
    assert _bind_as(client, b08_env, "m", o1, "missing", '"2"').status_code == 404
    wrong_office = _upload_as(client, b08_env, "m", "branch_photo", o2, png)
    assert _bind_as(client, b08_env, "m", o1, wrong_office.json()["id"], '"2"').status_code == 404
    reading_photo = _upload_as(client, b08_env, "e", "reading_photo", o1, png)
    assert _bind_as(client, b08_env, "m", o1, reading_photo.json()["id"], '"2"').status_code == 422
    expired = _upload_as(client, b08_env, "m", "branch_photo", o1, png)
    with admin.begin() as db:
        db.execute(
            text("UPDATE attachments SET expires_at = now() - interval '1 hour' WHERE id = :id"),
            {"id": expired.json()["id"]},
        )
    assert _bind_as(client, b08_env, "m", o1, expired.json()["id"], '"2"').status_code == 404
    others_file = _upload_as(client, b08_env, "m2", "branch_photo", o1, png)
    assert _bind_as(client, b08_env, "m", o1, others_file.json()["id"], '"2"').status_code == 404
    with admin.connect() as db:
        assert (
            db.scalar(
                text("""
                    SELECT count(*) FROM attachment_links
                    WHERE parent_type = 'branch' AND parent_id = :branch
                      AND unlinked_at IS NULL
                """),
                {"branch": o1},
            )
            == 1
        )

    # Replacement closes the old link; both contents stay readable through history.
    replacement = _upload_as(
        client,
        b08_env,
        "m",
        "branch_photo",
        o1,
        jpeg,
        filename="new.jpg",
        content_type="image/jpeg",
    )
    replaced = _bind_as(client, b08_env, "m", o1, replacement.json()["id"], '"2"')
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["photo_id"] == replacement.json()["id"]
    assert replaced.headers["etag"] == '"3"'
    with admin.connect() as db:
        assert (
            db.scalar(
                text("""
                    SELECT count(*) FROM attachment_links
                    WHERE parent_type = 'branch' AND parent_id = :branch
                      AND unlinked_at IS NULL
                """),
                {"branch": o1},
            )
            == 1
        )
    _csrf(client, b08_env, "e")
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 200
    assert client.get(f"/api/v1/files/{replacement.json()['id']}/content").status_code == 200

    # Explicit null detaches; history remains readable through the parent scope.
    removed = _bind_as(client, b08_env, "m", o1, None, '"3"')
    assert removed.status_code == 200, removed.text
    assert removed.json()["photo_id"] is None
    assert removed.headers["etag"] == '"4"'
    with admin.connect() as db:
        assert (
            db.scalar(
                text("""
                    SELECT count(*) FROM attachment_links
                    WHERE parent_type = 'branch' AND parent_id = :branch
                      AND unlinked_at IS NULL
                """),
                {"branch": o1},
            )
            == 0
        )
    _csrf(client, b08_env, "e")
    assert client.get(f"/api/v1/files/{first['id']}/content").status_code == 200
    assert client.get(f"/api/v1/files/{replacement.json()['id']}/content").status_code == 200

    # Concurrent binding of one branch version leaves one link and one audit event.
    photo_one = _upload_as(client, b08_env, "m", "branch_photo", o1, png)
    photo_two = _upload_as(
        client,
        b08_env,
        "m2",
        "branch_photo",
        o1,
        jpeg,
        filename="two.jpg",
        content_type="image/jpeg",
    )
    first_client = TestClient(create_app())
    second_client = TestClient(create_app())
    first_client.__enter__()
    second_client.__enter__()
    try:
        token_one = _csrf(first_client, b08_env, "m")
        token_two = _csrf(second_client, b08_env, "m2")
        barrier = threading.Barrier(2)

        def bind_concurrently(cli: TestClient, token: str, photo: str):
            barrier.wait(timeout=10)
            return _bind(cli, token, o1, photo, '"4"')

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                future.result(timeout=30)
                for future in (
                    pool.submit(bind_concurrently, first_client, token_one, photo_one.json()["id"]),
                    pool.submit(
                        bind_concurrently, second_client, token_two, photo_two.json()["id"]
                    ),
                )
            ]
    finally:
        first_client.__exit__(None, None, None)
        second_client.__exit__(None, None, None)
    assert sorted(response.status_code for response in outcomes) == [200, 412]
    with admin.connect() as db:
        active_links = db.scalar(
            text("""
                SELECT count(*) FROM attachment_links
                WHERE parent_type = 'branch' AND parent_id = :branch
                  AND unlinked_at IS NULL
            """),
            {"branch": o1},
        )
        version = db.scalar(
            text("SELECT version FROM offices WHERE office_id = :branch"), {"branch": o1}
        )
        office_audits = db.scalar(
            text("""
                SELECT count(*) FROM audit_events
                WHERE entity_type = 'office' AND entity_id = :branch
            """),
            {"branch": o1},
        )
    assert active_links == 1
    assert version == 5
    assert office_audits == 4

    # A fresh backend instance on the same volume still serves linked bytes.
    persisted = _upload_as(
        client,
        b08_env,
        "m",
        "branch_photo",
        o1,
        webp,
        filename="persist.webp",
        content_type="image/webp",
    )
    assert _bind_as(client, b08_env, "m", o1, persisted.json()["id"], '"5"').status_code == 200
    with TestClient(create_app()) as restarted:
        _csrf(restarted, b08_env, "e")
        restored = restarted.get(f"/api/v1/files/{persisted.json()['id']}/content")
        assert restored.status_code == 200
        assert restored.headers["content-type"] == "image/webp"
        assert restored.content == webp


def test_b08_context_switch_and_substitution(b08_env) -> None:
    client: TestClient = b08_env["client"]
    admin = b08_env["admin"]
    o1 = b08_env["o1"]
    o2 = b08_env["o2"]

    csrf = _login(client, b08_env["emails"]["multi"])
    session = client.get("/api/v1/session").json()
    active = session["active_context"]
    assert active["scope"]["id"] == o1
    context_one = active["id"]
    context_two = next(
        item["id"]
        for item in session["contexts"]
        if item["scope"]["id"] == o2 and item["role"] == "E"
    )
    uploaded = _upload_as(client, b08_env, "multi", "reading_photo", o1, _image("PNG"))
    assert uploaded.status_code == 201, uploaded.text
    file_id = uploaded.json()["id"]
    csrf = _login(client, b08_env["emails"]["multi"])
    assert client.get(f"/api/v1/files/{file_id}/content").status_code == 200
    created = client.put(
        f"/api/v1/branches/{o1}/attendance/{_month(-1)}",
        json={"visitor_count": 3, "reason": "context"},
        headers={"X-CSRF-Token": csrf, "If-None-Match": "*"},
    )
    assert created.status_code == 200, created.text

    switched = client.put(
        "/api/v1/session/context",
        json={"context_id": context_two},
        headers={"X-CSRF-Token": csrf},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["active_context"]["scope"]["id"] == o2
    assert client.get(f"/api/v1/files/{file_id}/content").status_code == 404
    assert client.get(f"/api/v1/branches/{o1}/attendance?month={_month(-1)}").status_code == 404
    assert (
        client.put(
            f"/api/v1/branches/{o1}/attendance/{_month(-2)}",
            json={"visitor_count": 1, "reason": "wrong context"},
            headers={"X-CSRF-Token": csrf, "If-None-Match": "*"},
        ).status_code
        == 404
    )

    back = client.put(
        "/api/v1/session/context",
        json={"context_id": context_one},
        headers={"X-CSRF-Token": csrf},
    )
    assert back.status_code == 200
    assert client.get(f"/api/v1/files/{file_id}/content").status_code == 200
    assert client.get(f"/api/v1/branches/{o1}/attendance?month={_month(-1)}").status_code == 200

    # In a substitution context the actor edits the actor's own profile.
    csrf = _login(client, b08_env["emails"]["e2"])
    session = client.get("/api/v1/session").json()
    substitution = next(
        item for item in session["contexts"] if item["scope"]["id"] == o1 and item["role"] == "E"
    )
    chosen = client.put(
        "/api/v1/session/context",
        json={"context_id": substitution["id"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert chosen.status_code == 200, chosen.text
    profile = client.get("/api/v1/me")
    assert profile.status_code == 200
    assert profile.json()["id"] == b08_env["users"]["e2"]
    changed = client.patch(
        "/api/v1/me",
        json={"position": "замещающий"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["version"] == 2
    with admin.connect() as db:
        audit = (
            db.execute(
                text("""
                    SELECT actor_id, principal_id, context_id FROM audit_events
                    WHERE entity_type = 'user' AND entity_id = :id
                    ORDER BY occurred_at DESC LIMIT 1
                """),
                {"id": b08_env["users"]["e2"]},
            )
            .mappings()
            .one()
        )
    assert audit["actor_id"] == b08_env["users"]["e2"]
    assert audit["principal_id"] == b08_env["users"]["e"]
    assert audit["context_id"] == substitution["id"]
    assert client.get(f"/api/v1/branches/{o1}/attendance?month={_month(-1)}").status_code == 200
    uploaded = _upload(client, csrf, purpose="reading_photo", branch_id=o1, data=_image("PNG"))
    assert uploaded.status_code == 201, uploaded.text


def test_b08_storage_is_isolated_between_primary_and_demo(monkeypatch, tmp_path) -> None:
    demo_url = os.environ.get("DEMO_DATABASE_URL")
    demo_migration = os.environ.get("DEMO_MIGRATION_DATABASE_URL")
    primary_url = os.environ.get("DATABASE_URL")
    if not demo_url or not demo_migration or not primary_url:
        pytest.skip("Primary and demo database URLs are required")
    monkeypatch.setenv("CSRF_HMAC_KEY", CSRF_KEY)
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("FILE_STORAGE_DIR", str(tmp_path / "files"))
    from sqlalchemy.engine import make_url

    demo_name = make_url(demo_url).database
    primary_name = make_url(primary_url).database
    assert demo_name and primary_name and demo_name != primary_name
    png = _image("PNG")
    attachment_id = None

    with TestClient(create_app()) as client:
        session = client.post("/api/v1/demo/session", json={"persona_id": "demo_e"})
        assert session.status_code == 200, session.text
        csrf = session.json()["csrf_token"]
        uploaded = client.post(
            "/api/v1/files",
            files={"file": ("demo.png", png, "image/png")},
            data={"purpose": "reading_photo", "branch_id": "1201"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
        )
        assert uploaded.status_code == 201, uploaded.text
        attachment_id = uploaded.json()["id"]
        assert client.get(f"/api/v1/files/{attachment_id}/content").status_code == 200
        directories = {path.name for path in (tmp_path / "files").iterdir() if path.is_dir()}
        assert len(directories) == 1
        only = next(iter(directories))
        assert only.startswith(f"{demo_name}-")
        assert demo_name != primary_name
    try:
        demo_admin = create_engine(demo_migration)
        try:
            with demo_admin.begin() as db:
                db.execute(
                    text("DELETE FROM attachments WHERE id = :id"),
                    {"id": attachment_id},
                )
                db.execute(text("DELETE FROM idempotency_records WHERE actor_id = 'demo_e'"))
                db.execute(text("DELETE FROM sessions WHERE actor_id = 'demo_e'"))
        finally:
            demo_admin.dispose()
    finally:
        pass


def test_b08_calendar_bounds_and_count_limits(b08_env) -> None:
    client: TestClient = b08_env["client"]
    admin = b08_env["admin"]
    o1 = b08_env["o1"]
    csrf_e = _csrf(client, b08_env, "e")

    for month in ("0000-01", "0000-12", "10000-01", "2026-13"):
        assert client.get(f"/api/v1/branches/{o1}/attendance?month={month}").status_code == 400, (
            month
        )
        assert client.get(f"/api/v1/branches/{o1}/comfort?month={month}").status_code == 400, month
        assert (
            client.put(
                f"/api/v1/branches/{o1}/attendance/{month}",
                json={"visitor_count": 1, "reason": "bad month"},
                headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
            ).status_code
            == 400
        ), month

    # Leading zeros are legal calendar years; 0001-01 is the lower day boundary.
    lower = client.get(f"/api/v1/branches/{o1}/attendance?month=0001-01")
    assert lower.status_code == 200, lower.text
    assert lower.json() == {"month": "0001-01", "record": None}
    lower_put = client.put(
        f"/api/v1/branches/{o1}/attendance/0001-01",
        json={"visitor_count": 1, "reason": "lower boundary"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert lower_put.status_code == 200, lower_put.text
    assert lower_put.json()["month"] == "0001-01"
    assert client.get(f"/api/v1/branches/{o1}/comfort?month=0001-01").status_code == 200

    # 9999-12 has no next month: comfort must handle the calendar upper boundary.
    upper = client.get(f"/api/v1/branches/{o1}/comfort?month=9999-12")
    assert upper.status_code == 200, upper.text
    assert upper.json() == {"items": [], "next_cursor": None}
    assert client.get(f"/api/v1/branches/{o1}/attendance?month=9999-12").status_code == 200
    future_put = client.put(
        f"/api/v1/branches/{o1}/attendance/9999-12",
        json={"visitor_count": 1, "reason": "future"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert future_put.status_code == 422, future_put.text

    # The maximum PostgreSQL integer is accepted; the next value is a validation error.
    month = _month(-7)
    maximum = client.put(
        f"/api/v1/branches/{o1}/attendance/{month}",
        json={"visitor_count": 2_147_483_647, "reason": "max"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert maximum.status_code == 200, maximum.text
    assert maximum.json()["visitor_count"] == 2_147_483_647
    too_large = client.put(
        f"/api/v1/branches/{o1}/attendance/{month}",
        json={"visitor_count": 2_147_483_648, "reason": "too large"},
        headers={"X-CSRF-Token": csrf_e, "If-Match": '"1"'},
    )
    assert too_large.status_code == 422, too_large.text
    with admin.connect() as db:
        row = (
            db.execute(
                text("""
                    SELECT id, count, version FROM visitor_counts
                    WHERE office_id = :office AND month = :month
                """),
                {"office": o1, "month": date.fromisoformat(f"{month}-01")},
            )
            .mappings()
            .one()
        )
    assert row["count"] == 2_147_483_647
    assert row["version"] == 1
    assert _audit_count(admin, "attendance", row["id"]) == 1


def test_b08_scope_is_read_in_the_same_snapshot_as_records(b08_env) -> None:
    client: TestClient = b08_env["client"]
    admin = b08_env["admin"]
    o1 = b08_env["o1"]
    month = _month(-8)
    csrf_e = _csrf(client, b08_env, "e")
    created = client.put(
        f"/api/v1/branches/{o1}/attendance/{month}",
        json={"visitor_count": 4, "reason": "snapshot"},
        headers={"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
    )
    assert created.status_code == 200, created.text
    observation = client.post(
        f"/api/v1/branches/{o1}/comfort",
        json={"observed_on": f"{month}-05", "temperature_c": "20.00"},
        headers={"X-CSRF-Token": csrf_e, "Idempotency-Key": _idem()},
    )
    assert observation.status_code == 201, observation.text
    app_engine = client.app.state.app_state.engine
    assert app_engine is not None

    def get_with_scope_loss(path: str, marker: str):
        csrf_z = _csrf(client, b08_env, "z")
        assert csrf_z
        injected = {"done": False}

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            if injected["done"] or marker not in statement:
                return
            injected["done"] = True
            with admin.begin() as db:
                db.execute(
                    text("UPDATE offices SET zone_id = NULL WHERE office_id = :id"),
                    {"id": o1},
                )

        event.listen(app_engine, "before_cursor_execute", before_cursor_execute)
        try:
            response = client.get(path)
        finally:
            event.remove(app_engine, "before_cursor_execute", before_cursor_execute)
        with admin.begin() as db:
            db.execute(
                text("UPDATE offices SET zone_id = :zone WHERE office_id = :id"),
                {"zone": b08_env["zone_id"], "id": o1},
            )
        return response, injected["done"]

    attendance, attendance_injected = get_with_scope_loss(
        f"/api/v1/branches/{o1}/attendance?month={month}", "visitor_counts"
    )
    assert attendance_injected is True
    assert attendance.status_code == 404, attendance.text
    assert _code(attendance) == "NOT_FOUND"
    assert "record" not in attendance.json()

    comfort, comfort_injected = get_with_scope_loss(
        f"/api/v1/branches/{o1}/comfort?month={month}", "comfort_reports"
    )
    assert comfort_injected is True
    assert comfort.status_code == 404, comfort.text
    assert _code(comfort) == "NOT_FOUND"
    assert "items" not in comfort.json()

    # The same requests succeed after the zone is restored.
    _csrf(client, b08_env, "z")
    assert client.get(f"/api/v1/branches/{o1}/attendance?month={month}").status_code == 200
    assert client.get(f"/api/v1/branches/{o1}/comfort?month={month}").status_code == 200
