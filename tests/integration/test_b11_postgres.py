"""PostgreSQL 16 integration tests for B11: equipment, readings, periods and fields."""

from __future__ import annotations

import io
import os
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

from app.main import create_app

PASSWORD = "SecretPass123!"
CSRF_KEY = "synthetic-b11-csrf-key-0123456789"
BUSINESS_TODAY = datetime.now(ZoneInfo("Europe/Moscow")).date()


@pytest.fixture
def b11_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CSRF_HMAC_KEY", CSRF_KEY)
    monkeypatch.setenv("FILE_STORAGE_DIR", str(tmp_path / "files"))
    app_url = os.environ.get("DATABASE_URL")
    admin_url = os.environ.get("MIGRATION_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.fail("DATABASE_URL and MIGRATION_DATABASE_URL are required")
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    suf = secrets.token_hex(4)
    reg = 9300 + int(suf[:3], 16) % 500
    org_id, zone_id = f"org_{suf}", f"zone_{suf}"
    o1, o2 = f"o1_{suf}", f"o2_{suf}"
    users = {
        "e1": f"e1_{suf}",
        "e2": f"e2_{suf}",
        "m": f"m_{suf}",
        "z": f"z_{suf}",
        "r": f"r_{suf}",
        "a": f"a_{suf}",
    }
    kind_id, resource_id = f"kind_{suf}", f"res_{suf}"
    tariff_id = f"tariff_{suf}"
    from argon2 import PasswordHasher

    pw_hash = PasswordHasher().hash(PASSWORD)
    with admin_engine.begin() as db:
        db.execute(
            text("INSERT INTO regions(region_code,name,center_city) VALUES (:r,'R','C')"),
            {"r": reg},
        )
        db.execute(text("INSERT INTO organizations(id,name) VALUES (:id,'Org')"), {"id": org_id})
        db.execute(text("INSERT INTO service_zones(id,name) VALUES (:id,'Zone')"), {"id": zone_id})
        for office_id, code in ((o1, f"C1-{suf}"), (o2, f"C2-{suf}")):
            db.execute(
                text("""
                    INSERT INTO offices(office_id, code, name, region_code, organization_id,
                      zone_id, type_id, status)
                    VALUES (:id, :code, :code, :region, :org, :zone, 'standard', 'active')
                """),
                {"id": office_id, "code": code, "region": reg, "org": org_id, "zone": zone_id},
            )
        for kind, ident, label in (
            ("region", str(reg), f"R-{suf}"),
            ("organization", org_id, f"Org {suf}"),
            ("zone", zone_id, f"Zone {suf}"),
            ("branch", o1, o1),
            ("branch", o2, o2),
            ("network", "net", "Network"),
        ):
            db.execute(
                text(
                    "INSERT INTO access_scopes(kind,id,label) VALUES (:kind,:id,:label) "
                    "ON CONFLICT (kind,id) DO NOTHING"
                ),
                {"kind": kind, "id": ident, "label": label},
            )
        db.execute(
            text("""
                INSERT INTO dictionary_items(id, dictionary, code, name, sort_order)
                VALUES (:id, 'equipment', :code, 'Счётчик', 1)
            """),
            {"id": kind_id, "code": f"kind-{suf}"},
        )
        db.execute(
            text("""
                INSERT INTO dictionary_items(id, dictionary, code, name, unit, tariff_bands)
                VALUES (:id, 'resource', :code, 'Вода', 'm3', '["default"]'::jsonb)
            """),
            {"id": resource_id, "code": f"res-{suf}"},
        )
        db.execute(
            text("""
                INSERT INTO tariffs(id, region_code, resource, price, unit, valid_from)
                VALUES (:id, :region, :resource, 42.50, 'm3', DATE '2023-01-01')
            """),
            {"id": tariff_id, "region": reg, "resource": resource_id},
        )
        for user_id in users.values():
            db.execute(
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
        for assignment, user, role, kind, scope in (
            (f"a_e1_{suf}", users["e1"], "E", "branch", o1),
            (f"a_e2_{suf}", users["e2"], "E", "branch", o2),
            (f"a_m_{suf}", users["m"], "M", "organization", org_id),
            (f"a_z_{suf}", users["z"], "Z", "zone", zone_id),
            (f"a_r_{suf}", users["r"], "R", "region", str(reg)),
            (f"a_a_{suf}", users["a"], "A", "network", "net"),
        ):
            db.execute(
                text("""
                    INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,status)
                    VALUES (:a,:u,:r,:k,:s,'active')
                """),
                {"a": assignment, "u": user, "r": role, "k": kind, "s": scope},
            )
    env = {
        "admin": admin_engine,
        "suffix": suf,
        "region": reg,
        "org_id": org_id,
        "zone_id": zone_id,
        "o1": o1,
        "o2": o2,
        "kind_id": kind_id,
        "resource_id": resource_id,
        "users": users,
        "emails": {key: f"{value}@example.invalid" for key, value in users.items()},
        "storage": tmp_path / "files",
    }
    try:
        with TestClient(create_app()) as client:
            env["client"] = client
            yield env
    finally:
        with admin_engine.begin() as db:
            db.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
            db.execute(
                text("DELETE FROM audit_events WHERE actor_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            db.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))
            db.execute(
                text("DELETE FROM idempotency_records WHERE actor_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            db.execute(
                text("DELETE FROM sessions WHERE actor_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            db.execute(
                text("""
                    DELETE FROM attachment_links WHERE attachment_id IN (
                      SELECT id FROM attachments WHERE office_id IN (:o1,:o2)
                    )
                """),
                {"o1": o1, "o2": o2},
            )
            db.execute(
                text("DELETE FROM attachments WHERE office_id IN (:o1,:o2)"),
                {"o1": o1, "o2": o2},
            )
            db.execute(
                text(
                    "DELETE FROM readings WHERE meter_id IN "
                    "(SELECT meter_id FROM meters WHERE office_id IN (:o1,:o2))"
                ),
                {"o1": o1, "o2": o2},
            )
            db.execute(
                text("DELETE FROM meters WHERE office_id IN (:o1,:o2)"),
                {"o1": o1, "o2": o2},
            )
            db.execute(
                text("DELETE FROM equipment WHERE office_id IN (:o1,:o2)"),
                {"o1": o1, "o2": o2},
            )
            db.execute(
                text("DELETE FROM reading_periods WHERE office_id IN (:o1,:o2)"),
                {"o1": o1, "o2": o2},
            )
            db.execute(
                text("DELETE FROM custom_field_definitions WHERE name LIKE :p"),
                {"p": f"%{suf}%"},
            )
            db.execute(
                text("DELETE FROM tariffs WHERE resource IN (:kind,:res, :notariff)"),
                {
                    "kind": kind_id,
                    "res": resource_id,
                    "notariff": f"res_notariff_{suf}",
                },
            )
            db.execute(
                text("DELETE FROM dictionary_items WHERE name LIKE :p OR id IN (:kind,:res)"),
                {"p": f"%{suf}%", "kind": kind_id, "res": resource_id},
            )
            db.execute(
                text("DELETE FROM assignments WHERE user_id = ANY(:uids)"),
                {"uids": list(users.values())},
            )
            db.execute(
                text("DELETE FROM offices WHERE office_id IN (:o1,:o2)"),
                {"o1": o1, "o2": o2},
            )
            db.execute(
                text("DELETE FROM users WHERE id = ANY(:uids)"), {"uids": list(users.values())}
            )
            db.execute(
                text("DELETE FROM access_scopes WHERE id IN (:o1,:o2,:org,:zone,:reg)"),
                {"o1": o1, "o2": o2, "org": org_id, "zone": zone_id, "reg": str(reg)},
            )
            db.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": org_id})
            db.execute(text("DELETE FROM service_zones WHERE id = :id"), {"id": zone_id})
            db.execute(text("DELETE FROM regions WHERE region_code = :r"), {"r": reg})
        admin_engine.dispose()


def _login(client: TestClient, env: dict, role: str) -> str:
    response = client.post(
        "/api/v1/session", json={"login": env["emails"][role], "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def _idem() -> str:
    return str(uuid.uuid4())


def _code(response) -> str:
    return response.json()["error"]["code"]


def _create_channel(
    client: TestClient,
    env: dict,
    *,
    branch: str | None = None,
    resource: str | None = None,
    initial: str = "100",
    valid_from: str = "2026-10-01",
    serial: str | None = None,
    key: str | None = None,
):
    csrf = _login(client, env, "z")
    return client.post(
        "/api/v1/equipment",
        json={
            "branch_id": branch or env["o1"],
            "kind_id": env["kind_id"],
            "serial": serial or f"SN-{uuid.uuid4().hex[:8]}",
            "valid_from": valid_from,
            "next_service_date": "2026-12-01",
            "resource_id": resource or env["resource_id"],
            "initial_value": initial,
            "reason": "B11 channel",
        },
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": key or _idem()},
    )


def _post_reading(
    client: TestClient,
    env: dict,
    *,
    branch: str,
    meter: str,
    value: str,
    day: str = "2026-10-31",
    role: str = "e1",
    acknowledged: list[str] | None = None,
    photo: str | None = None,
    key: str | None = None,
    csrf: str | None = None,
):
    if csrf is None:
        csrf = _login(client, env, role)
    payload = {
        "branch_id": branch,
        "meter_id": meter,
        "reading_date": day,
        "value": value,
        "acknowledged_warnings": acknowledged or [],
    }
    if photo is not None:
        payload["photo_id"] = photo
    return client.post(
        "/api/v1/readings",
        json=payload,
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": key or _idem()},
    )


def test_b11_equipment_lifecycle_and_scope(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    created = _create_channel(client, b11_env, serial="SN-OLD")
    assert created.status_code == 201, created.text
    body = created.json()
    equipment = body["equipment"]
    meter = equipment["id"]
    assert equipment["branch_id"] == o1
    assert equipment["resource"]["id"] == b11_env["resource_id"]
    assert equipment["unit"] == "m3"
    assert equipment["tariff_band"] == "default"
    assert equipment["service_status"] == "due_soon"
    assert equipment["allowed_actions"] == [
        "PATCH /equipment/{id}",
        "POST /equipment/{id}/replace",
        "POST /equipment/{id}/archive",
    ]
    assert body["initial_reading_id"]
    assert client.post("/api/v1/equipment", json={}, headers={}).status_code in {401, 403, 422}

    _login(client, b11_env, "e1")
    visible = client.get("/api/v1/equipment", params={"branch_id": o1})
    assert visible.status_code == 200
    assert [item["id"] for item in visible.json()["items"]] == [meter]
    assert visible.json()["items"][0]["service_status"] == "due_soon"
    assert client.get(f"/api/v1/equipment/{meter}").status_code == 200
    _login(client, b11_env, "e2")
    assert client.get(f"/api/v1/equipment/{meter}").status_code == 404
    assert (
        client.get("/api/v1/equipment", params={"branch_id": b11_env["o2"]}).json()["items"] == []
    )
    # The channel moved out of the actor's scope through the equipment office scope.
    csrf_z = _login(client, b11_env, "z")
    patched = client.patch(
        f"/api/v1/equipment/{meter}",
        json={"serial": "SN-NEW", "next_service_date": "2026-11-20", "reason": "service"},
        headers={"X-CSRF-Token": csrf_z, "If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["serial"] == "SN-NEW"
    assert patched.json()["service_status"] == "overdue"
    assert (
        client.patch(
            f"/api/v1/equipment/{meter}",
            json={"serial": "STALE", "reason": "stale"},
            headers={"X-CSRF-Token": csrf_z, "If-Match": '"1"'},
        ).status_code
        == 412
    )
    assert (
        client.patch(
            f"/api/v1/equipment/{meter}",
            json={"serial": "NO-CSRF", "reason": "no csrf"},
            headers={"If-Match": '"2"'},
        ).status_code
        == 403
    )

    replaced = client.post(
        f"/api/v1/equipment/{meter}/replace",
        json={
            "on_date": "2026-10-20",
            "old_final": "120.00",
            "new_serial": "SN-REPLACEMENT",
            "new_initial": "0",
            "new_service_date": "2027-01-01",
            "reason": "B11 replacement",
        },
        headers={"X-CSRF-Token": csrf_z, "Idempotency-Key": _idem(), "If-Match": '"2"'},
    )
    assert replaced.status_code == 200, replaced.text
    replacement = replaced.json()
    assert replacement["old_equipment"]["valid_to"] == "2026-10-20"
    assert (
        replacement["old_equipment"]["replacement_meter_id"] == replacement["new_equipment"]["id"]
    )
    assert replacement["new_equipment"]["previous_meter_id"] == meter
    assert replacement["final_reading_id"] and replacement["initial_reading_id"]
    with admin.connect() as db:
        old_final = db.execute(
            text("SELECT value, is_final FROM readings WHERE id = :id"),
            {"id": replacement["final_reading_id"]},
        ).one()
        new_initial = db.execute(
            text("SELECT value, is_baseline FROM readings WHERE id = :id"),
            {"id": replacement["initial_reading_id"]},
        ).one()
    assert old_final == (Decimal("120.00"), True)
    assert new_initial == (Decimal("0"), True)
    # The old series is closed for ordinary input after the replacement.
    late = _post_reading(client, b11_env, branch=o1, meter=meter, value="130")
    assert late.status_code in {404, 409, 422}

    # Archive requires a final value for a channel and closes the series atomically.
    archive_channel = _create_channel(client, b11_env, serial="SN-ARCHIVE")
    archive_id = archive_channel.json()["equipment"]["id"]
    _post_reading(client, b11_env, branch=o1, meter=archive_id, value="105")
    csrf_z = _login(client, b11_env, "z")
    missing_final = client.post(
        f"/api/v1/equipment/{archive_id}/archive",
        json={"on_date": "2026-11-20", "reason": "retire"},
        headers={"X-CSRF-Token": csrf_z, "Idempotency-Key": _idem(), "If-Match": '"1"'},
    )
    assert missing_final.status_code == 422
    archived = client.post(
        f"/api/v1/equipment/{archive_id}/archive",
        json={"on_date": "2026-11-20", "final_value": "120.00", "reason": "retire"},
        headers={"X-CSRF-Token": csrf_z, "Idempotency-Key": _idem(), "If-Match": '"1"'},
    )
    assert archived.status_code == 200, archived.text
    assert archived.json()["equipment"]["valid_to"] == "2026-11-20"
    assert archived.json()["equipment"]["service_status"] == "archived"
    assert archived.json()["final_reading_id"]


def test_b11_t03_validate_create_revision(b11_env) -> None:
    client: TestClient = b11_env["client"]
    created = _create_channel(client, b11_env, serial="SN-T03")
    meter = created.json()["equipment"]["id"]
    csrf = _login(client, b11_env, "e1")
    validated = client.post(
        "/api/v1/readings/validate",
        json={
            "branch_id": b11_env["o1"],
            "meter_id": meter,
            "reading_date": "2026-10-31",
            "value": "101.00",
            "purpose": "manual",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert validated.status_code == 200, validated.text
    preview = validated.json()
    assert preview["valid"] is True
    assert preview["warnings"] == []
    assert preview["previous_value"] == "100"
    assert preview["expected_cost_rub"] == "42.50"

    key = str(uuid.uuid4())
    reading = _post_reading(
        client, b11_env, branch=b11_env["o1"], meter=meter, value="101.00", key=key
    )
    assert reading.status_code == 201, reading.text
    payload = reading.json()
    first_id = payload["id"]
    assert payload["value"] == "101.00"
    assert payload["previous_value"] == "100"
    assert payload["consumption"] == "1.00"
    assert payload["tariff"] == "42.50"
    assert payload["cost_rub"] == "42.50"
    assert payload["author"]["id"] == b11_env["users"]["e1"]
    assert payload["allowed_actions"] == ["PATCH /readings/{id}"]
    assert client.get(f"/api/v1/readings/{first_id}").status_code == 200

    # Repeating the same idempotency key returns the original reading.
    again = _post_reading(
        client, b11_env, branch=b11_env["o1"], meter=meter, value="101.00", key=key
    )
    assert again.status_code == 201
    assert again.json()["id"] == first_id

    listed = client.get(
        "/api/v1/readings",
        params={"branch_id": b11_env["o1"], "month": "2026-10"},
    )
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 2  # baseline + T03 reading
    t03 = next(item for item in listed.json()["items"] if item["id"] == first_id)
    assert (t03["consumption"], t03["cost_rub"]) == ("1.00", "42.50")

    csrf = _login(client, b11_env, "e1")
    patched = client.patch(
        f"/api/v1/readings/{first_id}",
        json={"value": "102.00", "reason": "correct measurement"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    corrected = patched.json()
    assert corrected["version"] == 2
    assert corrected["value"] == "102.00"
    assert corrected["consumption"] == "2.00"
    assert corrected["cost_rub"] == "85.00"
    detail = client.get(f"/api/v1/readings/{first_id}")
    assert detail.status_code == 200
    assert len(detail.json()["revisions"]) == 1
    assert detail.json()["revisions"][0]["old_value"] == "101.00"
    assert detail.json()["revisions"][0]["new_value"] == "102.00"
    assert detail.json()["revisions"][0]["reason"] == "correct measurement"
    assert (
        client.patch(
            f"/api/v1/readings/{corrected['id']}",
            json={"value": "103.00", "reason": "stale"},
            headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
        ).status_code
        == 412
    )
    # Foreign context and the closed-period checks are covered below.
    future = _post_reading(
        client, b11_env, branch=b11_env["o1"], meter=meter, value="110", day="2027-01-01"
    )
    assert future.status_code == 422
    duplicate = _post_reading(client, b11_env, branch=b11_env["o1"], meter=meter, value="110")
    assert duplicate.status_code == 409
    negative = _post_reading(
        client, b11_env, branch=b11_env["o1"], meter=meter, value="-1", day="2026-10-30"
    )
    assert negative.status_code == 422
    csrf_e2 = _login(client, b11_env, "e2")
    foreign = client.patch(
        f"/api/v1/readings/{corrected['id']}",
        json={"value": "104.00", "reason": "foreign"},
        headers={"X-CSRF-Token": csrf_e2, "If-Match": '"2"'},
    )
    assert foreign.status_code == 404

    # Missing tariff keeps quantity but leaves the cost empty.
    other_resource = f"res_notariff_{b11_env['suffix']}"
    with b11_env["admin"].begin() as db:
        db.execute(
            text("""
                INSERT INTO dictionary_items(id, dictionary, code, name, unit, tariff_bands)
                VALUES (:id, 'resource', :code, 'Без тарифа', 'kWh', '["default"]'::jsonb)
            """),
            {"id": other_resource, "code": f"nt-{b11_env['suffix']}"},
        )
    channel = _create_channel(
        client, b11_env, resource=other_resource, initial="0", serial="SN-NOTARIFF"
    )
    assert channel.status_code == 201, channel.text
    no_cost = _post_reading(
        client,
        b11_env,
        branch=b11_env["o1"],
        meter=channel.json()["equipment"]["id"],
        value="3",
    )
    assert no_cost.status_code == 201, no_cost.text
    assert no_cost.json()["cost_rub"] is None


def test_b11_period_completeness_and_closed_guards(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(client, b11_env, serial="SN-PERIOD", valid_from="2026-09-30")
    meter = channel.json()["equipment"]["id"]
    csrf = _login(client, b11_env, "e1")

    period = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert period.status_code == 200, period.text
    first = period.json()
    assert first["status"] == "open"
    assert first["expected_meters"] == 1
    assert first["missing_meter_ids"] == [meter]
    assert first["can_close"] is False
    assert "MISSING_READINGS" in first["blocking_reasons"]
    assert period.headers["etag"] == f'"{first["version"]}"'
    again = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert again.json()["id"] == first["id"]
    assert again.json()["version"] == first["version"]

    reading = _post_reading(
        client, b11_env, branch=o1, meter=meter, value="101.00", day="2026-10-31"
    )
    assert reading.status_code == 201, reading.text
    full = client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()
    assert full["missing_meter_ids"] == []
    assert full["can_close"] is True
    assert full["allowed_actions"] == []
    _login(client, b11_env, "m")
    assert client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()["allowed_actions"] == [
        "POST /branches/{id}/periods/{month}/close"
    ]

    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO reading_periods(id, office_id, month, status, version, closed_at)
                VALUES (:id, :office, DATE '2026-10-01', 'closed', 2, now())
                ON CONFLICT (office_id, month) DO UPDATE SET status='closed',
                  version=reading_periods.version+1, closed_at=now()
            """),
            {"id": f"rp_b11_{b11_env['suffix']}", "office": o1},
        )
    closed = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"
    assert closed.json()["can_close"] is False
    assert "PERIOD_CLOSED" in closed.json()["blocking_reasons"]
    csrf = _login(client, b11_env, "e1")
    blocked_post = _post_reading(
        client, b11_env, branch=o1, meter=meter, value="102", day="2026-10-30"
    )
    assert blocked_post.status_code == 409
    assert _code(blocked_post) == "PERIOD_CLOSED"
    csrf = _login(client, b11_env, "e1")
    blocked_patch = client.patch(
        f"/api/v1/readings/{reading.json()['id']}",
        json={"value": "102.00", "reason": "closed month"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert blocked_patch.status_code == 409
    assert _code(blocked_patch) == "PERIOD_CLOSED"

    # An open predecessor cannot change when the next interval lies in a closed month.
    second = _create_channel(
        client,
        b11_env,
        branch=b11_env["o2"],
        initial="0",
        valid_from="2026-09-30",
        serial="SN-NEXT",
    )
    assert second.status_code == 201, second.text
    meter2 = second.json()["equipment"]["id"]
    october = _post_reading(
        client,
        b11_env,
        branch=b11_env["o2"],
        meter=meter2,
        value="100",
        day="2026-10-15",
        role="e2",
    )
    nov = _post_reading(
        client,
        b11_env,
        branch=b11_env["o2"],
        meter=meter2,
        value="110",
        day="2026-11-15",
        role="e2",
    )
    assert october.status_code == 201 and nov.status_code == 201
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO reading_periods(id, office_id, month, status, version, closed_at)
                VALUES (:id, :office, DATE '2026-11-01', 'closed', 1, now())
                ON CONFLICT (office_id, month) DO UPDATE SET status='closed',
                  version=reading_periods.version+1, closed_at=now()
            """),
            {"id": f"rp_b11_next_{b11_env['suffix']}", "office": b11_env["o2"]},
        )
    csrf_e2 = _login(client, b11_env, "e2")
    predecessor = client.patch(
        f"/api/v1/readings/{october.json()['id']}",
        json={"value": "105.00", "reason": "predecessor"},
        headers={"X-CSRF-Token": csrf_e2, "If-Match": '"1"'},
    )
    assert predecessor.status_code == 409
    assert _code(predecessor) == "PERIOD_CLOSED"


def test_b11_reading_photo_and_custom_fields(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(client, b11_env, initial="100", serial="SN-PHOTO")
    meter = channel.json()["equipment"]["id"]
    csrf_e1 = _login(client, b11_env, "e1")

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (5, 6, 7)).save(buffer, "PNG")
    photo = buffer.getvalue()
    uploaded = client.post(
        "/api/v1/files",
        files={"file": ("reading.png", photo, "image/png")},
        data={"purpose": "reading_photo", "branch_id": o1},
        headers={"X-CSRF-Token": csrf_e1, "Idempotency-Key": _idem()},
    )
    assert uploaded.status_code == 201, uploaded.text
    photo_id = uploaded.json()["id"]
    reading = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=meter,
        value="101.00",
        day="2026-10-30",
        photo=photo_id,
    )
    assert reading.status_code == 201, reading.text
    reading_id = reading.json()["id"]
    assert reading.json()["photo_id"] == photo_id
    assert client.get(f"/api/v1/files/{photo_id}/content").status_code == 200
    _login(client, b11_env, "e2")
    assert client.get(f"/api/v1/files/{photo_id}/content").status_code == 404

    # A photo from another branch cannot be attached to this reading.
    other_photo = client.post(
        "/api/v1/files",
        files={"file": ("other.png", photo, "image/png")},
        data={"purpose": "reading_photo", "branch_id": b11_env["o2"]},
        headers={"X-CSRF-Token": _login(client, b11_env, "e2"), "Idempotency-Key": _idem()},
    )
    assert other_photo.status_code == 201
    foreign_read = _post_reading(
        client,
        b11_env,
        branch=b11_env["o2"],
        meter=meter,
        value="102",
        day="2026-10-29",
        role="e2",
        photo=other_photo.json()["id"],
    )
    assert foreign_read.status_code in {404, 409, 422}

    # B07 typed field on a reading: author and open period drive can_write.
    csrf_a = _login(client, b11_env, "a")
    field = client.post(
        "/api/v1/custom-fields",
        json={
            "name": f"Показание {b11_env['suffix']}",
            "entity_type": "reading",
            "value_type": "number",
            "writer_roles": ["E"],
            "reason": "B11 field",
        },
        headers={"X-CSRF-Token": csrf_a, "Idempotency-Key": _idem()},
    )
    assert field.status_code == 201, field.text
    field_id = field.json()["id"]
    csrf_e1 = _login(client, b11_env, "e1")
    value_url = f"/api/v1/entities/reading/{reading_id}/custom-values/{field_id}"
    written = client.put(
        value_url,
        json={"value": "42.50", "reason": "reading note"},
        headers={"X-CSRF-Token": csrf_e1, "If-None-Match": "*"},
    )
    assert written.status_code == 200, written.text
    assert written.json()["version"] == 1
    values = client.get(f"/api/v1/entities/reading/{reading_id}/custom-values")
    assert values.status_code == 200
    stored = {item["field"]["id"]: item for item in values.json()["items"]}
    assert stored[field_id]["value"] == "42.50"

    _login(client, b11_env, "e2")
    assert client.get(f"/api/v1/entities/reading/{reading_id}/custom-values").status_code == 404
    csrf_e1 = _login(client, b11_env, "e1")
    patched = client.patch(
        f"/api/v1/readings/{reading_id}",
        json={"value": "102.00", "reason": "revision keeps custom"},
        headers={"X-CSRF-Token": csrf_e1, "If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    new_id = patched.json()["id"]
    copied = client.get(f"/api/v1/entities/reading/{new_id}/custom-values")
    assert copied.status_code == 200
    copied_items = {item["field"]["id"]: item for item in copied.json()["items"]}
    assert copied_items[field_id]["value"] == "42.50"
    definitions = client.get("/api/v1/custom-fields", params={"entity_type": "reading"})
    listed = {item["id"]: item for item in definitions.json()["items"]}
    assert listed[field_id]["has_values"] is True
    csrf_a = _login(client, b11_env, "a")
    blocked = client.patch(
        f"/api/v1/custom-fields/{field_id}",
        json={"value_type": "text", "reason": "type change"},
        headers={"X-CSRF-Token": csrf_a, "If-Match": '"1"'},
    )
    assert blocked.status_code == 409
    assert _code(blocked) == "FIELD_IN_USE"

    # Expired unlinked photos are rejected by the reading command.
    expired_upload = client.post(
        "/api/v1/files",
        files={"file": ("expired.png", photo, "image/png")},
        data={"purpose": "reading_photo", "branch_id": o1},
        headers={"X-CSRF-Token": _login(client, b11_env, "e1"), "Idempotency-Key": _idem()},
    )
    expired_id = expired_upload.json()["id"]
    with admin.begin() as db:
        db.execute(
            text("UPDATE attachments SET expires_at = now() - interval '1 hour' WHERE id = :id"),
            {"id": expired_id},
        )
    expired = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=meter,
        value="100.50",
        day="2026-10-28",
        photo=expired_id,
    )
    assert expired.status_code == 404


# ---------------------------------------------------------------------------
# B11-R1 helpers: closed periods, tariff versions, scoped state snapshots
# ---------------------------------------------------------------------------


def _set_period(admin, office_id: str, month: str, status: str = "closed") -> None:
    """SQL fixture for a period state; the close command itself belongs to B13."""
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO reading_periods(id, office_id, month, status, version, closed_at)
                VALUES (:id, :office, CAST(:month AS date), :status, 1,
                        CASE WHEN :status = 'closed' THEN now() ELSE NULL END)
                ON CONFLICT (office_id, month) DO UPDATE
                SET status = EXCLUDED.status,
                    version = reading_periods.version + 1,
                    closed_at = CASE WHEN EXCLUDED.status = 'closed' THEN now() ELSE NULL END
            """),
            {
                "id": f"rp_{uuid.uuid4().hex[:16]}",
                "office": office_id,
                "month": f"{month}-01",
                "status": status,
            },
        )


def _close_period(admin, office_id: str, month: str) -> None:
    _set_period(admin, office_id, month, "closed")


def _reopen_period(admin, office_id: str, month: str) -> None:
    _set_period(admin, office_id, month, "open")


def _add_tariff(admin, region: int, resource: str, price: str, valid_from: str, unit="m3") -> None:
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO tariffs(id, region_code, resource, price, unit, valid_from, tariff_band)
                VALUES (:id, :region, :resource, CAST(:price AS numeric), :unit,
                        CAST(:valid_from AS date), 'default')
                ON CONFLICT (region_code, resource, tariff_band, valid_from)
                DO UPDATE SET price = EXCLUDED.price
            """),
            {
                "id": f"tariff_{uuid.uuid4().hex[:16]}",
                "region": region,
                "resource": resource,
                "price": price,
                "unit": unit,
                "valid_from": valid_from,
            },
        )


def _interval_rows(admin, meter_id: str) -> list[tuple]:
    with admin.connect() as db:
        return [
            tuple(row)
            for row in db.execute(
                text("""
                    SELECT reading_date, consumption, tariff_price, cost_rub
                    FROM v_consumption_intervals WHERE meter_id = :meter
                    ORDER BY reading_date
                """),
                {"meter": meter_id},
            ).all()
        ]


def _reading_meta(admin, meter_id: str, reading_date: str) -> dict:
    with admin.connect() as db:
        return dict(
            db.execute(
                text("""
                    SELECT id, reading_id, revision_no, status, author_id
                    FROM readings
                    WHERE meter_id = :meter AND reading_date = CAST(:day AS date)
                      AND status = 'active'
                """),
                {"meter": meter_id, "day": reading_date},
            )
            .mappings()
            .one()
        )


def _meter_state(admin, meter_id: str) -> dict:
    with admin.connect() as db:
        return {
            "revisions": db.scalar(
                text("SELECT count(*) FROM readings WHERE meter_id = :meter"), {"meter": meter_id}
            ),
            "active": db.scalar(
                text("SELECT count(*) FROM readings WHERE meter_id = :meter AND status = 'active'"),
                {"meter": meter_id},
            ),
            "audit": db.scalar(
                text("""
                    SELECT count(*) FROM audit_events
                    WHERE entity_type = 'reading'
                      AND entity_id IN (SELECT id FROM readings WHERE meter_id = :meter)
                """),
                {"meter": meter_id},
            ),
            "intervals": _interval_rows(admin, meter_id),
        }


def _office_state(admin, office_ids: tuple[str, ...], uids: list[str]) -> dict:
    with admin.connect() as db:
        return {
            "readings": db.scalar(
                text("""
                    SELECT count(*) FROM readings r
                    JOIN meters m ON m.meter_id = r.meter_id
                    WHERE m.office_id = ANY(:offices)
                """),
                {"offices": list(office_ids)},
            ),
            "periods": db.scalar(
                text("SELECT count(*) FROM reading_periods WHERE office_id = ANY(:offices)"),
                {"offices": list(office_ids)},
            ),
            "links": db.scalar(
                text("""
                    SELECT count(*) FROM attachment_links l
                    JOIN attachments a ON a.id = l.attachment_id
                    WHERE a.office_id = ANY(:offices)
                """),
                {"offices": list(office_ids)},
            ),
            "audit": db.scalar(
                text("""
                    SELECT count(*) FROM audit_events
                    WHERE entity_type IN ('reading', 'equipment', 'reading_custom_value')
                      AND actor_id IN (SELECT id FROM users WHERE id = ANY(:uids))
                """),
                {"uids": uids},
            ),
        }


def _error_codes(response) -> list[str]:
    return [item["code"] for item in response.json()["errors"]]


def _validate(client, env, role, *, branch, meter, day, value, purpose, existing=None):
    csrf = _login(client, env, role)
    payload = {
        "branch_id": branch,
        "meter_id": meter,
        "reading_date": day,
        "value": value,
        "purpose": purpose,
    }
    if existing is not None:
        payload["existing_reading_id"] = existing
    return client.post("/api/v1/readings/validate", json=payload, headers={"X-CSRF-Token": csrf})


def test_b11_r1_cumulative_bounds_block(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(client, b11_env, initial="100", valid_from="2026-10-01")
    meter = channel.json()["equipment"]["id"]

    below = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-31",
        value="99.99",
        purpose="manual",
    )
    assert below.status_code == 200
    assert below.json()["valid"] is False
    assert _error_codes(below) == ["VALUE_DECREASE"]

    equal = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-31",
        value="100",
        purpose="manual",
    )
    assert equal.status_code == 200
    assert equal.json()["valid"] is True
    assert equal.json()["previous_value"] == "100"
    assert equal.json()["expected_cost_rub"] == "0.00"

    created = _post_reading(client, b11_env, branch=o1, meter=meter, value="100")
    assert created.status_code == 201, created.text
    assert created.json()["consumption"] == "0"
    after_create = _meter_state(admin, meter)

    csrf = _login(client, b11_env, "e1")
    buffer = io.BytesIO()
    Image.new("RGB", (6, 6), (1, 2, 3)).save(buffer, "PNG")
    photo = client.post(
        "/api/v1/files",
        files={"file": ("refused.png", buffer.getvalue(), "image/png")},
        data={"purpose": "reading_photo", "branch_id": o1},
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
    )
    assert photo.status_code == 201, photo.text
    refused = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=meter,
        value="99",
        day="2026-10-30",
        acknowledged=["VALUE_DECREASE"],
        photo=photo.json()["id"],
    )
    assert refused.status_code == 422
    assert _code(refused) == "VALIDATION_ERROR"
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM attachment_links WHERE attachment_id = :id"),
                {"id": photo.json()["id"]},
            )
            == 0
        )

    above_next = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-30",
        value="100.50",
        purpose="manual",
    )
    assert above_next.json()["valid"] is False
    assert _error_codes(above_next) == ["VALUE_ABOVE_NEXT"]
    # Equality with both neighbours stays valid.
    on_boundary = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-30",
        value="100",
        purpose="manual",
    )
    assert on_boundary.status_code == 200
    assert on_boundary.json()["valid"] is True

    # The lower-bound error is never cleared by an acknowledgement code.
    acknowledged_lower = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=meter,
        value="99.5",
        day="2026-10-29",
        acknowledged=["VALUE_DECREASE", "DATE_GAP", "ANOMALOUS_JUMP"],
    )
    assert acknowledged_lower.status_code == 422
    assert _code(acknowledged_lower) == "VALIDATION_ERROR"

    target = _reading_meta(admin, meter, "2026-10-31")
    csrf = _login(client, b11_env, "e1")
    patched = client.patch(
        f"/api/v1/readings/{target['id']}",
        json={"value": "99", "reason": "lower edit", "acknowledged_warnings": ["VALUE_DECREASE"]},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert patched.status_code == 422
    assert _code(patched) == "VALIDATION_ERROR"
    assert _meter_state(admin, meter) == after_create

    # A channel without a technical baseline falls back to meters.initial_value.
    plain = _create_channel(
        client, b11_env, initial="50", valid_from="2026-09-01", serial="SN-NOBASE"
    )
    plain_meter = plain.json()["equipment"]["id"]
    with admin.begin() as db:
        db.execute(
            text("DELETE FROM readings WHERE meter_id = :meter AND is_baseline"),
            {"meter": plain_meter},
        )
    plain_below = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=plain_meter,
        day="2026-10-31",
        value="49",
        purpose="manual",
    )
    assert plain_below.status_code == 200
    assert _error_codes(plain_below) == ["VALUE_DECREASE"]
    plain_equal = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=plain_meter,
        day="2026-10-31",
        value="50",
        purpose="manual",
    )
    assert plain_equal.json()["valid"] is True
    assert plain_equal.json()["previous_value"] == "50"
    plain_refused = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=plain_meter,
        value="49",
        acknowledged=["VALUE_DECREASE"],
    )
    assert plain_refused.status_code == 422
    assert _meter_state(admin, plain_meter)["revisions"] == 0
    plain_created = _post_reading(client, b11_env, branch=o1, meter=plain_meter, value="50")
    assert plain_created.status_code == 201, plain_created.text
    plain_after = _meter_state(admin, plain_meter)
    csrf = _login(client, b11_env, "e1")
    plain_patch = client.patch(
        f"/api/v1/readings/{plain_created.json()['id']}",
        json={"value": "49.75", "reason": "lower than initial"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert plain_patch.status_code == 422
    assert _code(plain_patch) == "VALIDATION_ERROR"
    assert _meter_state(admin, plain_meter) == plain_after


def test_b11_r1_warning_acknowledgement(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="0", valid_from="2026-05-01", serial="SN-WARN"
    )
    meter = channel.json()["equipment"]["id"]

    gap = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-08-01",
        value="10",
        purpose="manual",
    )
    assert gap.status_code == 200
    assert gap.json()["valid"] is True
    assert [item["code"] for item in gap.json()["warnings"]] == ["DATE_GAP"]

    unacknowledged = _post_reading(
        client, b11_env, branch=o1, meter=meter, value="10", day="2026-08-01"
    )
    assert unacknowledged.status_code == 422
    assert _code(unacknowledged) == "READING_WARNING"
    assert _meter_state(admin, meter)["revisions"] == 1  # baseline only

    acknowledged = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=meter,
        value="10",
        day="2026-08-01",
        acknowledged=["DATE_GAP"],
    )
    assert acknowledged.status_code == 201, acknowledged.text
    for day, value in (("2026-09-01", "20"), ("2026-10-01", "30")):
        posted = _post_reading(client, b11_env, branch=o1, meter=meter, value=value, day=day)
        assert posted.status_code == 201, posted.text

    jump = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-11-01",
        value="100",
        purpose="manual",
    )
    assert jump.status_code == 200
    assert jump.json()["valid"] is True
    assert [item["code"] for item in jump.json()["warnings"]] == ["ANOMALOUS_JUMP"]
    blocked_jump = _post_reading(
        client, b11_env, branch=o1, meter=meter, value="100", day="2026-11-01"
    )
    assert blocked_jump.status_code == 422
    assert _code(blocked_jump) == "READING_WARNING"
    stale_acknowledgement = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=meter,
        value="100",
        day="2026-11-01",
        acknowledged=["DATE_GAP"],
    )
    assert stale_acknowledgement.status_code == 422
    assert _code(stale_acknowledgement) == "READING_WARNING"
    accepted_jump = _post_reading(
        client,
        b11_env,
        branch=o1,
        meter=meter,
        value="100",
        day="2026-11-01",
        acknowledged=["ANOMALOUS_JUMP"],
    )
    assert accepted_jump.status_code == 201, accepted_jump.text
    assert accepted_jump.json()["consumption"] == "70"


def test_b11_r1_closed_successor_guard(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o2 = b11_env["o2"]
    _add_tariff(admin, b11_env["region"], b11_env["resource_id"], "50.00", "2026-11-01")
    channel = _create_channel(
        client, b11_env, branch=o2, initial="100", valid_from="2026-10-01", serial="SN-GUARD"
    )
    meter = channel.json()["equipment"]["id"]
    csrf = _login(client, b11_env, "e2")

    first = _post_reading(
        client, b11_env, branch=o2, meter=meter, value="105", day="2026-10-15", role="e2"
    )
    second = _post_reading(
        client, b11_env, branch=o2, meter=meter, value="120", day="2026-11-15", role="e2"
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    # Both open months first: the October interval and the November interval use the
    # tariff version effective on the closing date of each interval.
    assert second.json()["tariff"] == "50.00"
    assert second.json()["consumption"] == "15"
    assert first.json()["tariff"] == "42.50"
    inserted = _post_reading(
        client, b11_env, branch=o2, meter=meter, value="110", day="2026-10-29", role="e2"
    )
    assert inserted.status_code == 201, inserted.text
    assert _interval_rows(admin, meter) == [
        (date(2026, 10, 1), Decimal("0"), Decimal("42.50"), Decimal("0.00")),
        (date(2026, 10, 15), Decimal("5.00"), Decimal("42.50"), Decimal("212.50")),
        (date(2026, 10, 29), Decimal("5.00"), Decimal("42.50"), Decimal("212.50")),
        (date(2026, 11, 15), Decimal("10.00"), Decimal("50.00"), Decimal("500.00")),
    ]
    csrf = _login(client, b11_env, "e2")
    october = client.get("/api/v1/readings", params={"branch_id": o2, "month": "2026-10"})
    assert october.status_code == 200
    october_rows = {item["reading_date"]: item for item in october.json()["items"]}
    assert Decimal(october_rows["2026-10-15"]["consumption"]) == Decimal("5.00")
    assert Decimal(october_rows["2026-10-29"]["consumption"]) == Decimal("5.00")
    assert Decimal(october_rows["2026-10-15"]["cost_rub"]) == Decimal("212.50")
    november = client.get("/api/v1/readings", params={"branch_id": o2, "month": "2026-11"})
    assert Decimal(november.json()["items"][0]["consumption"]) == Decimal("10.00")
    assert Decimal(november.json()["items"][0]["cost_rub"]) == Decimal("500.00")
    assert Decimal(november.json()["items"][0]["tariff"]) == Decimal("50.00")

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (9, 9, 9)).save(buf, "PNG")
    photo = client.post(
        "/api/v1/files",
        files={"file": ("guard.png", buf.getvalue(), "image/png")},
        data={"purpose": "reading_photo", "branch_id": o2},
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
    )
    assert photo.status_code == 201, photo.text
    photo_id = photo.json()["id"]

    _close_period(admin, o2, "2026-11")
    before = _meter_state(admin, meter)
    blocked_key = _idem()
    blocked_post = _post_reading(
        client,
        b11_env,
        branch=o2,
        meter=meter,
        value="115",
        day="2026-10-30",
        role="e2",
        key=blocked_key,
    )
    assert blocked_post.status_code == 409
    assert _code(blocked_post) == "PERIOD_CLOSED"
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM idempotency_records WHERE idempotency_key = :key"),
                {"key": blocked_key},
            )
            == 0
        )
    last_october = _reading_meta(admin, meter, "2026-10-29")
    csrf = _login(client, b11_env, "e2")
    blocked_patch = client.patch(
        f"/api/v1/readings/{last_october['id']}",
        json={"value": "111", "reason": "open predecessor", "photo_id": photo_id},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert blocked_patch.status_code == 409
    assert _code(blocked_patch) == "PERIOD_CLOSED"
    assert _meter_state(admin, meter) == before
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM attachment_links WHERE attachment_id = :id"),
                {"id": photo_id},
            )
            == 0
        )

    preview = _validate(
        client,
        b11_env,
        "e2",
        branch=o2,
        meter=meter,
        day="2026-10-30",
        value="115",
        purpose="manual",
    )
    assert preview.status_code == 200
    assert preview.json()["valid"] is False
    assert _error_codes(preview) == ["PERIOD_CLOSED"]


def _logical_state(admin, logical_id: str) -> dict:
    with admin.connect() as db:
        return {
            "revisions": db.scalar(
                text("SELECT count(*) FROM readings WHERE reading_id = :id"), {"id": logical_id}
            ),
            "active": db.scalar(
                text("SELECT count(*) FROM readings WHERE reading_id = :id AND status = 'active'"),
                {"id": logical_id},
            ),
            "audit": db.scalar(
                text("""
                    SELECT count(*) FROM audit_events
                    WHERE entity_type = 'reading'
                      AND entity_id IN (SELECT id FROM readings WHERE reading_id = :id)
                """),
                {"id": logical_id},
            ),
        }


def test_b11_r1_active_revisions_history_and_actions(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(client, b11_env, initial="100", valid_from="2026-10-01")
    meter = channel.json()["equipment"]["id"]
    csrf = _login(client, b11_env, "e1")

    first = _post_reading(client, b11_env, branch=o1, meter=meter, value="101")
    assert first.status_code == 201, first.text
    old_revision = first.json()["id"]
    second = _post_reading(client, b11_env, branch=o1, meter=meter, value="111", day="2026-11-15")
    assert second.status_code == 201, second.text

    csrf = _login(client, b11_env, "e1")
    patched = client.patch(
        f"/api/v1/readings/{old_revision}",
        json={"value": "102", "reason": "correct measurement"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    active_revision = patched.json()["id"]
    assert patched.json()["version"] == 2
    logical = _reading_meta(admin, meter, "2026-10-31")["reading_id"]

    # The journal returns one active row per logical reading, not the replaced revision.
    october = client.get("/api/v1/readings", params={"branch_id": o1, "month": "2026-10"})
    assert october.status_code == 200
    items = october.json()["items"]
    assert [item["reading_date"] for item in items] == ["2026-10-01", "2026-10-31"]
    assert [item["version"] for item in items] == [1, 2]
    assert items[0]["is_baseline"] is True
    assert items[0]["allowed_actions"] == []
    assert items[1]["id"] == active_revision
    assert items[1]["allowed_actions"] == ["PATCH /readings/{id}"]
    # Cursor pagination also sees exactly the active revisions.
    first_page = client.get(
        "/api/v1/readings", params={"branch_id": o1, "month": "2026-10", "limit": "1"}
    ).json()
    assert len(first_page["items"]) == 1 and first_page["next_cursor"]
    second_page = client.get(
        "/api/v1/readings",
        params={
            "branch_id": o1,
            "month": "2026-10",
            "limit": "1",
            "cursor": first_page["next_cursor"],
        },
    ).json()
    assert len(second_page["items"]) == 1
    assert second_page["next_cursor"] is None
    assert {first_page["items"][0]["id"], second_page["items"][0]["id"]} == {
        item["id"] for item in items
    }

    # Previously issued IDs keep reading through the active revision and its history.
    by_old = client.get(f"/api/v1/readings/{old_revision}")
    assert by_old.status_code == 200, by_old.text
    detail = by_old.json()
    assert detail["id"] == active_revision
    assert detail["value"] == "102"
    assert detail["version"] == 2
    assert by_old.headers["etag"] == '"2"'
    assert len(detail["revisions"]) == 1
    history = detail["revisions"][0]
    assert Decimal(history["old_value"]) == Decimal("101")
    assert Decimal(history["new_value"]) == Decimal("102")
    assert history["reason"] == "correct measurement"
    assert history["actor_id"] == b11_env["users"]["e1"]
    assert history["request_id"]
    by_logical = client.get(f"/api/v1/readings/{logical}")
    assert by_logical.status_code == 200
    assert by_logical.json()["id"] == active_revision

    missing = client.get(f"/api/v1/readings/{uuid.uuid4()}")
    assert missing.status_code == 404
    _login(client, b11_env, "e2")
    foreign = client.get(f"/api/v1/readings/{old_revision}")
    assert foreign.status_code == 404
    assert _code(foreign) == _code(missing) == "NOT_FOUND"

    csrf = _login(client, b11_env, "e1")
    assert (
        client.patch(
            f"/api/v1/readings/{active_revision}",
            json={"value": "103", "reason": "stale"},
            headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
        ).status_code
        == 412
    )
    # A stale id of an available reading conflicts on the version, not on the card.
    assert (
        client.patch(
            f"/api/v1/readings/{old_revision}",
            json={"value": "103", "reason": "stale id"},
            headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
        ).status_code
        == 412
    )
    fresh = client.get(f"/api/v1/readings/{active_revision}")
    reread = client.patch(
        f"/api/v1/readings/{active_revision}",
        json={"value": "103", "reason": "fresh version"},
        headers={"X-CSRF-Token": csrf, "If-Match": fresh.headers["etag"]},
    )
    assert reread.status_code == 200, reread.text
    assert reread.json()["version"] == 3

    # Two conditional PATCH requests with one version: one revision and one audit event.
    raced = _post_reading(client, b11_env, branch=o1, meter=meter, value="105", day="2026-11-10")
    assert raced.status_code == 201, raced.text
    raced_logical = _reading_meta(admin, meter, "2026-11-10")["reading_id"]
    clients = [TestClient(create_app()), TestClient(create_app())]
    for cli in clients:
        cli.__enter__()
    try:
        tokens = [_login(cli, b11_env, "e1") for cli in clients]
        barrier = threading.Barrier(2)

        def update(cli: TestClient, token: str, value: str):
            barrier.wait(timeout=15)
            return cli.patch(
                f"/api/v1/readings/{raced.json()['id']}",
                json={"value": value, "reason": "concurrent"},
                headers={"X-CSRF-Token": token, "If-Match": '"1"'},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                future.result(timeout=40)
                for future in (
                    pool.submit(update, clients[0], tokens[0], "106"),
                    pool.submit(update, clients[1], tokens[1], "107"),
                )
            ]
    finally:
        for cli in clients:
            cli.__exit__(None, None, None)
    assert sorted(response.status_code for response in outcomes) == [200, 412]
    assert _code(next(item for item in outcomes if item.status_code == 412)) == "VERSION_CONFLICT"
    assert _logical_state(admin, raced_logical) == {"revisions": 2, "active": 1, "audit": 2}
    november = client.get("/api/v1/readings", params={"branch_id": o1, "month": "2026-11"})
    raced_rows = [item for item in november.json()["items"] if item["reading_date"] == "2026-11-10"]
    assert len(raced_rows) == 1
    assert raced_rows[0]["version"] == 2

    # Both affected periods drive allowed_actions and the closed guard.
    _close_period(admin, o1, "2026-11")
    _login(client, b11_env, "e1")
    closed_next = client.get(f"/api/v1/readings/{active_revision}").json()
    assert closed_next["allowed_actions"] == []
    csrf = _login(client, b11_env, "e1")
    blocked = client.patch(
        f"/api/v1/readings/{active_revision}",
        json={"value": "104", "reason": "closed successor"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"3"'},
    )
    assert blocked.status_code == 409
    assert _code(blocked) == "PERIOD_CLOSED"
    closed_preview = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-31",
        value="104",
        purpose="edit",
        existing=active_revision,
    )
    assert closed_preview.status_code == 200
    assert closed_preview.json()["valid"] is False
    assert _error_codes(closed_preview) == ["PERIOD_CLOSED"]
    _close_period(admin, o1, "2026-10")
    _login(client, b11_env, "e1")
    assert client.get(f"/api/v1/readings/{active_revision}").json()["allowed_actions"] == []


def test_b11_r1_validate_by_purpose(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    o2 = b11_env["o2"]
    uids = list(b11_env["users"].values())
    channel = _create_channel(
        client, b11_env, initial="0", valid_from="2026-10-01", serial="SN-PURPOSE"
    )
    meter = channel.json()["equipment"]["id"]
    early = _post_reading(client, b11_env, branch=o1, meter=meter, value="10", day="2026-10-10")
    latest = _post_reading(client, b11_env, branch=o1, meter=meter, value="100", day="2026-10-20")
    assert early.status_code == 201 and latest.status_code == 201
    existing = latest.json()["id"]
    with admin.connect() as db:
        baseline = db.scalar(
            text("""
                SELECT id FROM readings
                WHERE meter_id = :meter AND is_baseline AND status = 'active'
            """),
            {"meter": meter},
        )
    # The technical baseline was created by Z; a same-author preview still reports the
    # protected state rather than the authorship check.
    with admin.begin() as db:
        db.execute(
            text("UPDATE readings SET author_id = :author WHERE id = :id"),
            {"author": b11_env["users"]["e1"], "id": baseline},
        )

    before = _office_state(admin, (o1, o2), uids)
    manual = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-25",
        value="103",
        purpose="manual",
    )
    assert manual.status_code == 200 and manual.json()["valid"] is True
    edit = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-20",
        value="102",
        purpose="edit",
        existing=existing,
    )
    assert edit.status_code == 200 and edit.json()["valid"] is True
    technical = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-01",
        value="1",
        purpose="edit",
        existing=baseline,
    )
    assert technical.status_code == 200
    assert technical.json()["valid"] is False
    assert _error_codes(technical) == ["INVALID_TRANSITION"]

    # Role and operation preconditions follow the future mutations in OpenAPI.
    for role, purpose in (("e1", "import"), ("e1", "replacement"), ("e1", "correction")):
        forbidden = _validate(
            client,
            b11_env,
            role,
            branch=o1,
            meter=meter,
            day="2026-10-20",
            value="101",
            purpose=purpose,
            existing=existing if purpose == "correction" else None,
        )
        assert forbidden.status_code == 403, (role, purpose)
    assert (
        _validate(
            client,
            b11_env,
            "e1",
            branch=o1,
            meter=meter,
            day="2026-10-25",
            value="103",
            purpose="manual",
        ).status_code
        == 200
    )
    assert (
        _validate(
            client,
            b11_env,
            "m",
            branch=o1,
            meter=meter,
            day="2026-10-25",
            value="103",
            purpose="manual",
        ).status_code
        == 403
    )
    import_preview = _validate(
        client,
        b11_env,
        "m",
        branch=o1,
        meter=meter,
        day="2026-10-25",
        value="101",
        purpose="import",
    )
    assert import_preview.status_code == 200 and import_preview.json()["valid"] is True
    replacement = _validate(
        client,
        b11_env,
        "z",
        branch=o1,
        meter=meter,
        day="2026-10-25",
        value="105",
        purpose="replacement",
    )
    assert replacement.status_code == 200 and replacement.json()["valid"] is True
    # The replacement command cannot follow an active reading on or after its boundary.
    late_replacement = _validate(
        client,
        b11_env,
        "z",
        branch=o1,
        meter=meter,
        day="2026-10-19",
        value="104",
        purpose="replacement",
    )
    assert late_replacement.status_code == 200
    assert late_replacement.json()["valid"] is False
    assert "INVALID_TRANSITION" in _error_codes(late_replacement)
    correction = _validate(
        client,
        b11_env,
        "m",
        branch=o1,
        meter=meter,
        day="2026-10-20",
        value="5",
        purpose="correction",
        existing=existing,
    )
    assert correction.status_code == 200
    assert correction.json()["valid"] is False
    # Both affected periods are open and the value is below the predecessor.
    assert set(_error_codes(correction)) == {"PERIOD_OPEN", "VALUE_DECREASE"}

    # A foreign author cannot preview the versioned edit that the command rejects.
    with admin.begin() as db:
        db.execute(
            text("UPDATE readings SET author_id = :author WHERE id = :id"),
            {"author": b11_env["users"]["e2"], "id": existing},
        )
    _login(client, b11_env, "e1")
    assert client.get(f"/api/v1/readings/{existing}").json()["allowed_actions"] == []
    foreign_author = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-20",
        value="101",
        purpose="edit",
        existing=existing,
    )
    assert foreign_author.status_code == 403
    csrf = _login(client, b11_env, "e1")
    foreign_patch = client.patch(
        f"/api/v1/readings/{existing}",
        json={"value": "101", "reason": "foreign author"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert foreign_patch.status_code == 403
    with admin.begin() as db:
        db.execute(
            text("UPDATE readings SET author_id = :author WHERE id = :id"),
            {"author": b11_env["users"]["e1"], "id": existing},
        )

    # Identity, scope and missing-card rules match the commands.
    assert (
        _validate(
            client,
            b11_env,
            "e1",
            branch=o1,
            meter=meter,
            day="2026-10-21",
            value="101",
            purpose="edit",
            existing=existing,
        ).status_code
        == 422
    )
    assert (
        _validate(
            client,
            b11_env,
            "e1",
            branch=o1,
            meter=meter,
            day="2026-10-20",
            value="101",
            purpose="edit",
            existing=str(uuid.uuid4()),
        ).status_code
        == 404
    )
    assert (
        _validate(
            client,
            b11_env,
            "e2",
            branch=o1,
            meter=meter,
            day="2026-10-25",
            value="101",
            purpose="manual",
        ).status_code
        == 404
    )
    with admin.begin() as db:
        db.execute(text("UPDATE offices SET status = 'closed' WHERE office_id = :id"), {"id": o1})
    inactive = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-25",
        value="103",
        purpose="manual",
    )
    assert inactive.status_code == 200
    assert inactive.json()["valid"] is False
    assert "BRANCH_INACTIVE" in _error_codes(inactive)
    with admin.begin() as db:
        db.execute(text("UPDATE offices SET status = 'active' WHERE office_id = :id"), {"id": o1})
    assert _office_state(admin, (o1, o2), uids) == before

    # A closed interval is a blocking reason for ordinary operations, while the
    # correction preview models the closed-period request of M.
    _close_period(admin, o1, "2026-10")
    after_close = _office_state(admin, (o1, o2), uids)
    closed_edit = _validate(
        client,
        b11_env,
        "e1",
        branch=o1,
        meter=meter,
        day="2026-10-20",
        value="101",
        purpose="edit",
        existing=existing,
    )
    assert closed_edit.status_code == 200
    assert closed_edit.json()["valid"] is False
    assert _error_codes(closed_edit) == ["PERIOD_CLOSED"]
    closed_edit_replacement = _validate(
        client,
        b11_env,
        "z",
        branch=o1,
        meter=meter,
        day="2026-10-25",
        value="105",
        purpose="replacement",
    )
    assert closed_edit_replacement.json()["valid"] is False
    assert "PERIOD_CLOSED" in _error_codes(closed_edit_replacement)
    closed_import = _validate(
        client,
        b11_env,
        "m",
        branch=o1,
        meter=meter,
        day="2026-10-25",
        value="101",
        purpose="import",
    )
    assert closed_import.json()["valid"] is False
    assert "PERIOD_CLOSED" in _error_codes(closed_import)
    closed_correction = _validate(
        client,
        b11_env,
        "m",
        branch=o1,
        meter=meter,
        day="2026-10-20",
        value="99",
        purpose="correction",
        existing=existing,
    )
    assert closed_correction.status_code == 200
    assert closed_correction.json()["valid"] is True
    assert closed_correction.json()["errors"] == []
    assert _office_state(admin, (o1, o2), uids) == after_close


def test_b11_r1_period_completeness(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    o2 = b11_env["o2"]

    ongoing = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-ONGOING"
    )
    ongoing_id = ongoing.json()["equipment"]["id"]
    retired = _create_channel(
        client, b11_env, initial="0", valid_from="2026-10-01", serial="SN-RETIRED"
    )
    retired_id = retired.json()["equipment"]["id"]
    replaced = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-REPLACED"
    )
    replaced_id = replaced.json()["equipment"]["id"]

    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=retired_id, value="5", day="2026-10-19"
        ).status_code
        == 201
    )
    csrf_z = _login(client, b11_env, "z")
    archived = client.post(
        f"/api/v1/equipment/{retired_id}/archive",
        json={"on_date": "2026-10-20", "final_value": "6", "reason": "retire"},
        headers={"X-CSRF-Token": csrf_z, "Idempotency-Key": _idem(), "If-Match": '"1"'},
    )
    assert archived.status_code == 200, archived.text

    csrf_z = _login(client, b11_env, "z")
    replaced_body = client.post(
        f"/api/v1/equipment/{replaced_id}/replace",
        json={
            "on_date": "2026-10-20",
            "old_final": "110",
            "new_serial": "SN-REPLACED-2",
            "new_initial": "0",
            "new_service_date": "2027-01-01",
            "reason": "replacement",
        },
        headers={"X-CSRF-Token": csrf_z, "Idempotency-Key": _idem(), "If-Match": '"1"'},
    )
    assert replaced_body.status_code == 200, replaced_body.text
    new_replaced_id = replaced_body.json()["new_equipment"]["id"]

    first = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert first.status_code == 200, first.text
    period = first.json()
    assert period["expected_meters"] == 4  # ongoing + retired + both replacement series
    assert set(period["missing_meter_ids"]) == {ongoing_id, new_replaced_id}
    assert period["can_close"] is False
    assert "MISSING_READINGS" in period["blocking_reasons"]
    assert period["close_due_on"] == "2026-11-05"
    assert first.headers["etag"] == f'"{period["version"]}"'
    again = client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()
    assert (again["id"], again["version"]) == (period["id"], period["version"])

    # A mid-month reading and the initial point do not complete the month.
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=ongoing_id, value="101", day="2026-10-15"
        ).status_code
        == 201
    )
    mid_month = client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()
    assert ongoing_id in mid_month["missing_meter_ids"]
    assert mid_month["can_close"] is False

    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=ongoing_id, value="102", day="2026-10-31"
        ).status_code
        == 201
    )
    completed_ongoing = client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()
    assert completed_ongoing["missing_meter_ids"] == [new_replaced_id]

    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=new_replaced_id, value="5", day="2026-10-31"
        ).status_code
        == 201
    )
    ready = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    body = ready.json()
    assert body["missing_meter_ids"] == []
    assert body["can_close"] is True
    assert body["blocking_reasons"] == []
    october_journal = client.get(
        "/api/v1/readings", params={"branch_id": o1, "month": "2026-10"}
    ).json()["items"]
    finals = {item["meter_id"] for item in october_journal if item["is_final"]}
    assert {retired_id, replaced_id} <= finals
    _login(client, b11_env, "m")
    manager = client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()
    assert manager["allowed_actions"] == ["POST /branches/{id}/periods/{month}/close"]
    _login(client, b11_env, "e1")
    assert client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()["allowed_actions"] == []

    # An available month without channels keeps a stable empty period row.
    _login(client, b11_env, "e2")
    empty_first = client.get(f"/api/v1/branches/{o2}/periods/2026-10")
    assert empty_first.status_code == 200, empty_first.text
    empty = empty_first.json()
    assert empty["status"] == "open"
    assert empty["expected_meters"] == 0
    assert empty["missing_meter_ids"] == []
    assert empty["can_close"] is False
    assert empty["blocking_reasons"] == ["NO_ACTIVE_METERS"]
    assert empty_first.headers["etag"] == f'"{empty["version"]}"'
    empty_again = client.get(f"/api/v1/branches/{o2}/periods/2026-10").json()
    assert (empty_again["id"], empty_again["version"]) == (empty["id"], empty["version"])

    # The current and future months are never closeable.
    _login(client, b11_env, "e1")
    current = client.get(f"/api/v1/branches/{o1}/periods/2026-11").json()
    assert current["can_close"] is False
    assert "MONTH_NOT_FINISHED" in current["blocking_reasons"]
    assert current["expected_meters"] == 2  # only the two series open in November
    assert current["allowed_actions"] == []
    _login(client, b11_env, "m")
    assert client.get(f"/api/v1/branches/{o1}/periods/2026-11").json()["allowed_actions"] == []
    assert (
        client.get(f"/api/v1/branches/{o1}/periods/2026-12").json()["blocking_reasons"][0]
        == "MONTH_NOT_FINISHED"
    )
    upper = client.get(f"/api/v1/branches/{o2}/periods/9999-12")
    assert upper.status_code == 200, upper.text
    assert upper.json()["close_due_on"] == "9999-12-31"
    assert upper.json()["can_close"] is False

    _close_period(admin, o1, "2026-10")
    _login(client, b11_env, "m")
    closed = client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()
    assert closed["status"] == "closed"
    assert closed["can_close"] is False
    assert closed["blocking_reasons"][0] == "PERIOD_CLOSED"
    assert closed["allowed_actions"] == []
    assert closed["id"] == body["id"]


def test_b11_r1_channel_serial_source_and_runtime_rights(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-CARD-1"
    )
    meter = channel.json()["equipment"]["id"]
    reading = _post_reading(client, b11_env, branch=o1, meter=meter, value="101")
    assert reading.status_code == 201, reading.text

    # DATABASE.md keeps the serial of a channel in meters, so the card reads meters.
    with admin.begin() as db:
        db.execute(
            text("UPDATE meters SET serial = 'SN-METER' WHERE meter_id = :id"), {"id": meter}
        )
        db.execute(
            text("UPDATE equipment SET serial = 'SN-EQUIPMENT' WHERE id = :id"), {"id": meter}
        )
    _login(client, b11_env, "e1")
    card = client.get(f"/api/v1/equipment/{meter}")
    assert card.status_code == 200
    assert card.json()["serial"] == "SN-METER"
    detail = client.get(f"/api/v1/readings/{reading.json()['id']}")
    assert detail.status_code == 200
    assert detail.json()["meter_id"] == meter

    csrf_z = _login(client, b11_env, "z")
    patched = client.patch(
        f"/api/v1/equipment/{meter}",
        json={"serial": "SN-NEW", "reason": "serial"},
        headers={"X-CSRF-Token": csrf_z, "If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["serial"] == "SN-NEW"
    with admin.connect() as db:
        stored = db.execute(
            text("""
                SELECT m.serial, e.serial FROM meters m JOIN equipment e ON e.id = m.meter_id
                WHERE m.meter_id = :id
            """),
            {"id": meter},
        ).one()
    assert stored == ("SN-NEW", "SN-EQUIPMENT")

    # A card without a channel still keeps its serial in equipment.
    csrf_z = _login(client, b11_env, "z")
    plain = client.post(
        "/api/v1/equipment",
        json={
            "branch_id": o1,
            "kind_id": b11_env["kind_id"],
            "serial": "SN-PLAIN",
            "valid_from": "2026-10-01",
            "next_service_date": "2026-12-01",
            "reason": "equipment without channel",
        },
        headers={"X-CSRF-Token": csrf_z, "Idempotency-Key": _idem()},
    )
    assert plain.status_code == 201, plain.text
    plain_id = plain.json()["equipment"]["id"]
    assert plain.json()["equipment"]["serial"] == "SN-PLAIN"
    assert plain.json()["equipment"]["resource"] is None
    patched_plain = client.patch(
        f"/api/v1/equipment/{plain_id}",
        json={"serial": "SN-PLAIN-2", "reason": "serial"},
        headers={"X-CSRF-Token": csrf_z, "If-Match": '"1"'},
    )
    assert patched_plain.status_code == 200, patched_plain.text
    with admin.connect() as db:
        assert (
            db.scalar(text("SELECT serial FROM equipment WHERE id = :id"), {"id": plain_id})
            == "SN-PLAIN-2"
        )
        assert (
            db.scalar(text("SELECT count(*) FROM meters WHERE meter_id = :id"), {"id": plain_id})
            == 0
        )

    # The limited runtime role may write only the serial column of meters.
    app_engine = create_engine(os.environ["DATABASE_URL"])
    try:
        from app.db import limited_runtime_role

        with app_engine.connect() as db:
            assert limited_runtime_role(db) is True
        with app_engine.begin() as db:
            db.execute(
                text("UPDATE meters SET serial = 'SN-RUNTIME' WHERE meter_id = :id"),
                {"id": meter},
            )
        with pytest.raises(ProgrammingError), app_engine.begin() as db:
            db.execute(
                text("UPDATE meters SET initial_value = 0 WHERE meter_id = :id"),
                {"id": meter},
            )
    finally:
        app_engine.dispose()


def test_b11_r1_managed_concurrency_and_conditional_headers(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-RACE"
    )
    meter = channel.json()["equipment"]["id"]

    # Two POST requests with one idempotency key produce one effect and the same body.
    key = _idem()
    clients = [TestClient(create_app()), TestClient(create_app())]
    for cli in clients:
        cli.__enter__()
    try:
        tokens = [_login(cli, b11_env, "e1") for cli in clients]
        barrier = threading.Barrier(2)

        def create(cli: TestClient, token: str):
            barrier.wait(timeout=15)
            return cli.post(
                "/api/v1/readings",
                json={
                    "branch_id": o1,
                    "meter_id": meter,
                    "reading_date": "2026-10-20",
                    "value": "100.5",
                    "acknowledged_warnings": [],
                },
                headers={"X-CSRF-Token": token, "Idempotency-Key": key},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            same_key = [
                future.result(timeout=40)
                for future in (
                    pool.submit(create, clients[0], tokens[0]),
                    pool.submit(create, clients[1], tokens[1]),
                )
            ]
    finally:
        for cli in clients:
            cli.__exit__(None, None, None)
    assert [response.status_code for response in same_key] == [201, 201]
    assert same_key[0].json() == same_key[1].json()
    assert same_key[0].headers.get("etag") == same_key[1].headers.get("etag")
    first_id = same_key[0].json()["id"]
    meta = _reading_meta(admin, meter, "2026-10-20")
    assert meta["id"] == first_id
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM readings WHERE meter_id = :meter"), {"meter": meter}
            )
            == 2
        )
        assert (
            db.scalar(
                text("""
                    SELECT count(*) FROM idempotency_records
                    WHERE idempotency_key = :key
                """),
                {"key": key},
            )
            == 1
        )
    assert _meter_state(admin, meter)["audit"] == 1

    # Repeating the original key after the fact replays the stored result.
    replay = _post_reading(
        client, b11_env, branch=o1, meter=meter, value="100.5", day="2026-10-20", key=key
    )
    assert replay.status_code == 201
    assert replay.json() == same_key[0].json()
    assert replay.headers.get("etag") == same_key[0].headers.get("etag")

    # Two different keys for one channel/date: one success and one conflict.
    clients = [TestClient(create_app()), TestClient(create_app())]
    for cli in clients:
        cli.__enter__()
    try:
        tokens = [_login(cli, b11_env, "e1") for cli in clients]
        keys = [_idem(), _idem()]
        barrier = threading.Barrier(2)

        def create_distinct(cli: TestClient, token: str, idempotency_key: str):
            barrier.wait(timeout=15)
            return cli.post(
                "/api/v1/readings",
                json={
                    "branch_id": o1,
                    "meter_id": meter,
                    "reading_date": "2026-10-22",
                    "value": "101",
                    "acknowledged_warnings": [],
                },
                headers={"X-CSRF-Token": token, "Idempotency-Key": idempotency_key},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            distinct = [
                future.result(timeout=40)
                for future in (
                    pool.submit(create_distinct, clients[0], tokens[0], keys[0]),
                    pool.submit(create_distinct, clients[1], tokens[1], keys[1]),
                )
            ]
    finally:
        for cli in clients:
            cli.__exit__(None, None, None)
    assert sorted(response.status_code for response in distinct) == [201, 409]
    assert _code(next(item for item in distinct if item.status_code == 409)) == "DUPLICATE"
    with admin.connect() as db:
        assert (
            db.scalar(
                text("""
                    SELECT count(*) FROM readings
                    WHERE meter_id = :meter AND reading_date = DATE '2026-10-22'
                """),
                {"meter": meter},
            )
            == 1
        )
    assert _logical_state(admin, _reading_meta(admin, meter, "2026-10-22")["reading_id"]) == {
        "revisions": 1,
        "active": 1,
        "audit": 1,
    }

    # Conditional headers follow the versioned OpenAPI contract.
    csrf = _login(client, b11_env, "e1")
    current = client.get(f"/api/v1/readings/{first_id}")
    assert current.headers["etag"] == '"1"'
    no_match = client.patch(
        f"/api/v1/readings/{first_id}",
        json={"value": "100.75", "reason": "no header"},
        headers={"X-CSRF-Token": csrf},
    )
    assert no_match.status_code == 428
    assert _code(no_match) == "PRECONDITION_REQUIRED"
    malformed = client.patch(
        f"/api/v1/readings/{first_id}",
        json={"value": "100.75", "reason": "bad header"},
        headers={"X-CSRF-Token": csrf, "If-Match": "1"},
    )
    assert malformed.status_code == 400
    stale = client.patch(
        f"/api/v1/readings/{first_id}",
        json={"value": "100.75", "reason": "stale header"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"9"'},
    )
    assert stale.status_code == 412
    assert _code(stale) == "VERSION_CONFLICT"
    updated = client.patch(
        f"/api/v1/readings/{first_id}",
        json={"value": "100.75", "reason": "fresh header"},
        headers={"X-CSRF-Token": csrf, "If-Match": current.headers["etag"]},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2


def test_b11_r1_calendar_month_end(b11_env) -> None:
    client: TestClient = b11_env["client"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="0", valid_from="2024-02-01", serial="SN-LEAP"
    )
    meter = channel.json()["equipment"]["id"]

    february = client.get(f"/api/v1/branches/{o1}/periods/2024-02")
    assert february.status_code == 200, february.text
    body = february.json()
    assert body["expected_meters"] == 1
    assert body["missing_meter_ids"] == [meter]
    assert body["close_due_on"] == "2024-03-05"

    # A leap February ends on the 29th: the 28th is not the closing day.
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=meter, value="1", day="2024-02-28"
        ).status_code
        == 201
    )
    assert client.get(f"/api/v1/branches/{o1}/periods/2024-02").json()["missing_meter_ids"] == [
        meter
    ]
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=meter, value="2", day="2024-02-29"
        ).status_code
        == 201
    )
    complete = client.get(f"/api/v1/branches/{o1}/periods/2024-02").json()
    assert complete["missing_meter_ids"] == []
    assert complete["can_close"] is True


# ---------------------------------------------------------------------------
# B11-R2 regressions: equipment bounds, period points, detail snapshot, corrections
# ---------------------------------------------------------------------------


def _remove_readings(admin, meter_id: str) -> None:
    with admin.begin() as db:
        db.execute(text("DELETE FROM readings WHERE meter_id = :meter"), {"meter": meter_id})


def _equipment_snapshot(admin, meter_id: str) -> dict:
    with admin.connect() as db:
        equipment = dict(
            db.execute(
                text("""
                    SELECT version, valid_to, previous_meter_id, replacement_meter_id
                    FROM equipment WHERE id = :id
                """),
                {"id": meter_id},
            )
            .mappings()
            .one()
        )
        readings = [
            tuple(row)
            for row in db.execute(
                text("""
                    SELECT reading_date, revision_no, value, status, is_baseline, is_final
                    FROM readings WHERE meter_id = :meter
                    ORDER BY reading_date, revision_no
                """),
                {"meter": meter_id},
            ).all()
        ]
        audit = db.scalar(
            text("""
                SELECT count(*) FROM audit_events
                WHERE entity_type = 'equipment' AND entity_id = :id
            """),
            {"id": meter_id},
        )
        successors = db.scalar(
            text("SELECT count(*) FROM equipment WHERE previous_meter_id = :id"),
            {"id": meter_id},
        )
    return {
        "equipment": equipment,
        "readings": readings,
        "audit": audit,
        "successors": successors,
        "intervals": _interval_rows(admin, meter_id),
    }


def _replace_channel(
    client,
    csrf,
    meter: str,
    *,
    old_final: str,
    on_date: str = "2026-10-20",
    new_initial: str = "0",
    key: str | None = None,
):
    return client.post(
        f"/api/v1/equipment/{meter}/replace",
        json={
            "on_date": on_date,
            "old_final": old_final,
            "new_serial": f"SN-R2-{uuid.uuid4().hex[:8]}",
            "new_initial": new_initial,
            "new_service_date": "2027-01-01",
            "reason": "B11-R2 replacement",
        },
        headers={
            "X-CSRF-Token": csrf,
            "Idempotency-Key": key or _idem(),
            "If-Match": '"1"',
        },
    )


def _archive_channel(
    client,
    csrf,
    meter: str,
    *,
    final_value: str,
    on_date: str = "2026-10-20",
    key: str | None = None,
):
    return client.post(
        f"/api/v1/equipment/{meter}/archive",
        json={"on_date": on_date, "final_value": final_value, "reason": "B11-R2 archive"},
        headers={
            "X-CSRF-Token": csrf,
            "Idempotency-Key": key or _idem(),
            "If-Match": '"1"',
        },
    )


def _idempotency_count(admin, key: str) -> int:
    with admin.connect() as db:
        return db.scalar(
            text("SELECT count(*) FROM idempotency_records WHERE idempotency_key = :key"),
            {"key": key},
        )


def test_b11_r2_replace_initial_bound(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-REPL"
    )
    meter = channel.json()["equipment"]["id"]
    _remove_readings(admin, meter)

    below = _validate(
        client,
        b11_env,
        "z",
        branch=o1,
        meter=meter,
        day="2026-10-20",
        value="99",
        purpose="replacement",
    )
    assert below.status_code == 200
    assert below.json()["valid"] is False
    assert _error_codes(below) == ["VALUE_DECREASE"]
    assert below.json()["previous_value"] == "100"
    equal = _validate(
        client,
        b11_env,
        "z",
        branch=o1,
        meter=meter,
        day="2026-10-20",
        value="100",
        purpose="replacement",
    )
    assert equal.status_code == 200
    assert equal.json()["valid"] is True

    before = _equipment_snapshot(admin, meter)
    key = _idem()
    csrf = _login(client, b11_env, "z")
    rejected = _replace_channel(client, csrf, meter, old_final="99", key=key)
    assert rejected.status_code == 422
    assert _code(rejected) == "VALIDATION_ERROR"
    assert _equipment_snapshot(admin, meter) == before
    assert _idempotency_count(admin, key) == 0

    accepted = _replace_channel(client, csrf, meter, old_final="100")
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["old_equipment"]["valid_to"] == "2026-10-20"
    with admin.connect() as db:
        final = db.execute(
            text("SELECT value, is_final FROM readings WHERE id = :id"),
            {"id": accepted.json()["final_reading_id"]},
        ).one()
        successor = db.scalar(
            text("SELECT count(*) FROM equipment WHERE previous_meter_id = :id"), {"id": meter}
        )
    assert final == (Decimal("100"), True)
    assert successor == 1
    # The closing interval starts from meters.initial_value and is not negative.
    assert _interval_rows(admin, meter) == [
        (date(2026, 10, 20), Decimal("0"), Decimal("42.50"), Decimal("0.00"))
    ]

    # With a predecessor both the preview and the command use its value.
    predecessor = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-PRED"
    )
    pred_meter = predecessor.json()["equipment"]["id"]
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=pred_meter, value="110", day="2026-10-15"
        ).status_code
        == 201
    )
    pred_below = _validate(
        client,
        b11_env,
        "z",
        branch=o1,
        meter=pred_meter,
        day="2026-10-20",
        value="109",
        purpose="replacement",
    )
    assert pred_below.json()["valid"] is False
    assert _error_codes(pred_below) == ["VALUE_DECREASE"]
    assert pred_below.json()["previous_value"] == "110"
    csrf = _login(client, b11_env, "z")
    assert _replace_channel(client, csrf, pred_meter, old_final="109").status_code == 422
    assert _replace_channel(client, csrf, pred_meter, old_final="110").status_code == 200


def test_b11_r2_archive_initial_bound(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-ARCH"
    )
    meter = channel.json()["equipment"]["id"]
    _remove_readings(admin, meter)

    before = _equipment_snapshot(admin, meter)
    key = _idem()
    csrf = _login(client, b11_env, "z")
    rejected = _archive_channel(client, csrf, meter, final_value="99", key=key)
    assert rejected.status_code == 422
    assert _code(rejected) == "VALIDATION_ERROR"
    assert _equipment_snapshot(admin, meter) == before
    assert _idempotency_count(admin, key) == 0

    accepted = _archive_channel(client, csrf, meter, final_value="100")
    assert accepted.status_code == 200, accepted.text
    with admin.connect() as db:
        stored = db.execute(
            text("""
                SELECT e.valid_to, r.value, r.is_final
                FROM equipment e JOIN readings r ON r.id = :rid
                WHERE e.id = :id
            """),
            {"id": meter, "rid": accepted.json()["final_reading_id"]},
        ).one()
    assert stored == (date(2026, 10, 20), Decimal("100"), True)
    assert _interval_rows(admin, meter) == [
        (date(2026, 10, 20), Decimal("0"), Decimal("42.50"), Decimal("0.00"))
    ]

    # With a predecessor the archive final cannot fall below its cumulative value.
    predecessor = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-ARCH-PRED"
    )
    pred_meter = predecessor.json()["equipment"]["id"]
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=pred_meter, value="110", day="2026-10-15"
        ).status_code
        == 201
    )
    csrf = _login(client, b11_env, "z")
    assert _archive_channel(client, csrf, pred_meter, final_value="109").status_code == 422
    assert _archive_channel(client, csrf, pred_meter, final_value="110").status_code == 200


def test_b11_r2_initial_point_does_not_close_month(b11_env) -> None:
    client: TestClient = b11_env["client"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-31", serial="SN-R2-LATE"
    )
    meter = channel.json()["equipment"]["id"]

    first = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert first.status_code == 200, first.text
    period = first.json()
    assert period["expected_meters"] == 1
    assert period["missing_meter_ids"] == [meter]
    assert period["can_close"] is False
    assert "MISSING_READINGS" in period["blocking_reasons"]
    assert first.headers["etag"] == f'"{period["version"]}"'
    again = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert again.json()["id"] == period["id"]
    assert again.json()["version"] == period["version"]
    assert again.headers["etag"] == first.headers["etag"]

    _login(client, b11_env, "m")
    manager = client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()
    assert manager["allowed_actions"] == []
    assert manager["can_close"] is False

    # The channel does not exist yet in September and its October baseline does not
    # cover November either.
    _login(client, b11_env, "e1")
    september = client.get(f"/api/v1/branches/{o1}/periods/2026-09").json()
    assert september["expected_meters"] == 0
    assert september["blocking_reasons"] == ["NO_ACTIVE_METERS"]
    november = client.get(f"/api/v1/branches/{o1}/periods/2026-11").json()
    assert november["expected_meters"] == 1
    assert november["missing_meter_ids"] == [meter]


def test_b11_r2_final_and_replacement_points(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]

    covered = _create_channel(
        client, b11_env, initial="0", valid_from="2026-10-01", serial="SN-R2-COVERED"
    )
    covered_id = covered.json()["equipment"]["id"]
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=covered_id, value="1", day="2026-10-31"
        ).status_code
        == 201
    )

    retired = _create_channel(
        client, b11_env, initial="0", valid_from="2026-10-01", serial="SN-R2-NOFINAL"
    )
    retired_id = retired.json()["equipment"]["id"]
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=retired_id, value="5", day="2026-10-15"
        ).status_code
        == 201
    )
    # A series withdrawn inside the month without the special final reading.
    with admin.begin() as db:
        db.execute(
            text("UPDATE equipment SET valid_to = DATE '2026-10-20' WHERE id = :id"),
            {"id": retired_id},
        )

    replaced = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-LASTDAY"
    )
    replaced_id = replaced.json()["equipment"]["id"]
    csrf_z = _login(client, b11_env, "z")
    replaced_body = client.post(
        f"/api/v1/equipment/{replaced_id}/replace",
        json={
            "on_date": "2026-10-31",
            "old_final": "110",
            "new_serial": "SN-R2-LASTDAY-2",
            "new_initial": "0",
            "new_service_date": "2027-01-01",
            "reason": "last day replacement",
        },
        headers={"X-CSRF-Token": csrf_z, "Idempotency-Key": _idem(), "If-Match": '"1"'},
    )
    assert replaced_body.status_code == 200, replaced_body.text
    new_replaced_id = replaced_body.json()["new_equipment"]["id"]

    first = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert first.status_code == 200, first.text
    period = first.json()
    assert period["expected_meters"] == 4
    # The final of the old series covers the retirement date; the baseline of the new
    # series is not an ordinary closing reading.
    assert set(period["missing_meter_ids"]) == {retired_id, new_replaced_id}
    assert covered_id not in period["missing_meter_ids"]
    assert replaced_id not in period["missing_meter_ids"]
    assert period["can_close"] is False
    assert "MISSING_READINGS" in period["blocking_reasons"]
    second = client.get(f"/api/v1/branches/{o1}/periods/2026-10")
    assert second.json()["id"] == period["id"]
    assert second.json()["version"] == period["version"]
    assert second.headers["etag"] == first.headers["etag"]

    _login(client, b11_env, "m")
    assert client.get(f"/api/v1/branches/{o1}/periods/2026-10").json()["allowed_actions"] == []


def test_b11_r2_detail_snapshot_consistency(b11_env, monkeypatch) -> None:
    client: TestClient = b11_env["client"]
    o1 = b11_env["o1"]
    channel = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-SNAP"
    )
    meter = channel.json()["equipment"]["id"]
    created = _post_reading(client, b11_env, branch=o1, meter=meter, value="101", day="2026-10-31")
    assert created.status_code == 201, created.text
    first_id = created.json()["id"]

    import app.readings as readings_module

    started = threading.Event()
    original_payload = readings_module._reading_payload

    def delayed(*args, **kwargs):
        started.set()
        time.sleep(0.5)
        return original_payload(*args, **kwargs)

    monkeypatch.setattr(readings_module, "_reading_payload", delayed)
    result: dict = {}

    def fetch() -> None:
        thread_client = TestClient(create_app())
        thread_client.__enter__()
        try:
            _login(thread_client, b11_env, "e1")
            result["response"] = thread_client.get(f"/api/v1/readings/{first_id}")
        finally:
            thread_client.__exit__(None, None, None)

    thread = threading.Thread(target=fetch)
    thread.start()
    assert started.wait(5)
    # A real PATCH request starts after the card was fetched but before its history.
    patch_client = TestClient(create_app())
    patch_client.__enter__()
    try:
        csrf = _login(patch_client, b11_env, "e1")
        patched = patch_client.patch(
            f"/api/v1/readings/{first_id}",
            json={"value": "102", "reason": "snapshot race"},
            headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
        )
    finally:
        patch_client.__exit__(None, None, None)
    thread.join(15)
    assert not thread.is_alive()
    assert patched.status_code == 200, patched.text

    snapshot = result["response"]
    assert snapshot.status_code == 200
    body = snapshot.json()
    # The card, its revisions and the ETag belong to one consistent pre- or post-edit
    # snapshot; the edit cannot appear only in the history.
    assert body["version"] == int(snapshot.headers["etag"].strip('"'))
    assert len(body["revisions"]) == body["version"] - 1
    if body["revisions"]:
        assert Decimal(body["revisions"][-1]["new_value"]) == Decimal(body["value"])
    assert body["version"] in {1, 2}

    csrf = _login(client, b11_env, "e1")
    after = client.get(f"/api/v1/readings/{first_id}")
    assert after.status_code == 200
    assert after.json()["version"] == 2
    assert after.headers["etag"] == '"2"'
    assert len(after.json()["revisions"]) == 1
    assert Decimal(after.json()["revisions"][0]["old_value"]) == Decimal("101")
    assert Decimal(after.json()["revisions"][0]["new_value"]) == Decimal("102")
    # The id issued before the edit still resolves to the active revision.
    old_id = client.get(f"/api/v1/readings/{first_id}")
    assert old_id.json()["id"] == after.json()["id"]

    # A missing card and a card outside the scope at snapshot time give the same 404.
    missing = client.get(f"/api/v1/readings/{uuid.uuid4()}")
    assert missing.status_code == 404
    foreign_channel = _create_channel(
        client,
        b11_env,
        branch=b11_env["o2"],
        initial="0",
        valid_from="2026-10-01",
        serial="SN-R2-FOREIGN",
    )
    foreign_read = _post_reading(
        client,
        b11_env,
        branch=b11_env["o2"],
        meter=foreign_channel.json()["equipment"]["id"],
        value="1",
        day="2026-10-31",
        role="e2",
    )
    assert foreign_read.status_code == 201
    _login(client, b11_env, "e1")
    foreign = client.get(f"/api/v1/readings/{foreign_read.json()['id']}")
    assert foreign.status_code == 404
    assert _code(foreign) == _code(missing) == "NOT_FOUND"


def test_b11_r2_detail_scope_snapshot(b11_env, monkeypatch) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    org_id = b11_env["org_id"]
    other_org = f"other_org_{b11_env['suffix']}"
    channel = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-SCOPE"
    )
    meter = channel.json()["equipment"]["id"]
    created = _post_reading(client, b11_env, branch=o1, meter=meter, value="101", day="2026-10-31")
    assert created.status_code == 201

    import app.readings as readings_module

    started = threading.Event()
    original_payload = readings_module._reading_payload

    def delayed(*args, **kwargs):
        started.set()
        time.sleep(0.5)
        return original_payload(*args, **kwargs)

    with admin.begin() as db:
        db.execute(
            text("INSERT INTO organizations(id, name) VALUES (:id, 'Other')"),
            {"id": other_org},
        )
    move: dict = {}

    def move_office() -> None:
        with admin.begin() as db:
            db.execute(
                text("UPDATE offices SET organization_id = :org WHERE office_id = :office"),
                {"org": other_org, "office": o1},
            )
        move["done"] = True

    monkeypatch.setattr(readings_module, "_reading_payload", delayed)
    result: dict = {}

    def fetch() -> None:
        thread_client = TestClient(create_app())
        thread_client.__enter__()
        try:
            _login(thread_client, b11_env, "m")
            result["response"] = thread_client.get(f"/api/v1/readings/{created.json()['id']}")
        finally:
            thread_client.__exit__(None, None, None)

    thread = threading.Thread(target=fetch)
    thread.start()
    assert started.wait(5)
    mover = threading.Thread(target=move_office)
    mover.start()
    time.sleep(0.2)
    # The scope change blocks on the office row held by the detail snapshot.
    assert "done" not in move
    thread.join(15)
    mover.join(15)
    assert not thread.is_alive() and not mover.is_alive()
    assert "done" in move
    # The in-flight request used the scope of its snapshot.
    assert result["response"].status_code == 200
    assert result["response"].json()["version"] == 1

    try:
        _login(client, b11_env, "m")
        moved = client.get(f"/api/v1/readings/{created.json()['id']}")
        assert moved.status_code == 404
        missing = client.get(f"/api/v1/readings/{uuid.uuid4()}")
        assert missing.status_code == 404
        assert _code(moved) == _code(missing) == "NOT_FOUND"
    finally:
        with admin.begin() as db:
            db.execute(
                text("UPDATE offices SET organization_id = :org WHERE office_id = :office"),
                {"org": org_id, "office": o1},
            )
            db.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": other_org})


def test_b11_r2_correction_preview(b11_env) -> None:
    client: TestClient = b11_env["client"]
    admin = b11_env["admin"]
    o1 = b11_env["o1"]
    uids = list(b11_env["users"].values())
    channel = _create_channel(
        client, b11_env, initial="0", valid_from="2026-10-01", serial="SN-R2-CORR"
    )
    meter = channel.json()["equipment"]["id"]
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=meter, value="100", day="2026-10-10"
        ).status_code
        == 201
    )
    latest = _post_reading(client, b11_env, branch=o1, meter=meter, value="200", day="2026-10-20")
    assert latest.status_code == 201
    existing = latest.json()["id"]
    following = _post_reading(
        client, b11_env, branch=o1, meter=meter, value="300", day="2026-11-10"
    )
    assert following.status_code == 201

    def preview(value: str):
        return _validate(
            client,
            b11_env,
            "m",
            branch=o1,
            meter=meter,
            day="2026-10-20",
            value=value,
            purpose="correction",
            existing=existing,
        )

    # Both affected periods open: M has nothing to correct yet.
    both_open_state = _office_state(admin, (o1,), uids)
    both_open = preview("196")
    assert both_open.status_code == 200
    assert both_open.json()["valid"] is False
    assert _error_codes(both_open) == ["PERIOD_OPEN"]
    # The cumulative lower bound applies to corrections as well.
    below_both = preview("99")
    assert set(_error_codes(below_both)) == {"PERIOD_OPEN", "VALUE_DECREASE"}
    assert _office_state(admin, (o1,), uids) == both_open_state

    # A channel without a baseline exercises the meters.initial_value fallback.
    plain = _create_channel(
        client, b11_env, initial="100", valid_from="2026-10-01", serial="SN-R2-CORR-PLAIN"
    )
    plain_meter = plain.json()["equipment"]["id"]
    _remove_readings(admin, plain_meter)
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=plain_meter, value="150", day="2026-10-15"
        ).status_code
        == 201
    )
    assert (
        _post_reading(
            client, b11_env, branch=o1, meter=plain_meter, value="200", day="2026-10-20"
        ).status_code
        == 201
    )

    # A closed current interval is a valid correction target (T04 example: 200 -> 196).
    _close_period(admin, o1, "2026-10")
    closed_state = _office_state(admin, (o1,), uids)
    corrected = preview("196")
    assert corrected.status_code == 200
    assert corrected.json()["valid"] is True
    assert corrected.json()["errors"] == []
    assert corrected.json()["warnings"] == []
    assert Decimal(corrected.json()["previous_value"]) == Decimal("100")
    assert Decimal(corrected.json()["expected_cost_rub"]) == Decimal("4080.00")
    equal = preview("100")
    assert equal.json()["valid"] is True
    assert Decimal(equal.json()["previous_value"]) == Decimal("100")
    assert Decimal(equal.json()["expected_cost_rub"]) == Decimal("0.00")
    low = preview("99")
    assert low.json()["valid"] is False
    assert _error_codes(low) == ["VALUE_DECREASE"]
    high = preview("301")
    assert high.json()["valid"] is False
    assert _error_codes(high) == ["VALUE_ABOVE_NEXT"]

    # Without a predecessor the lower bound is meters.initial_value.
    first_reading = _reading_meta(admin, plain_meter, "2026-10-15")
    plain_low = _validate(
        client,
        b11_env,
        "m",
        branch=o1,
        meter=plain_meter,
        day="2026-10-15",
        value="99",
        purpose="correction",
        existing=first_reading["id"],
    )
    assert plain_low.json()["valid"] is False
    assert _error_codes(plain_low) == ["VALUE_DECREASE"]
    assert Decimal(plain_low.json()["previous_value"]) == Decimal("100")
    plain_equal = _validate(
        client,
        b11_env,
        "m",
        branch=o1,
        meter=plain_meter,
        day="2026-10-15",
        value="100",
        purpose="correction",
        existing=first_reading["id"],
    )
    assert plain_equal.json()["valid"] is True
    assert _office_state(admin, (o1,), uids) == closed_state

    # Only the following interval closed is also a valid correction target.
    _reopen_period(admin, o1, "2026-10")
    _close_period(admin, o1, "2026-11")
    next_closed_state = _office_state(admin, (o1,), uids)
    next_closed = preview("196")
    assert next_closed.status_code == 200
    assert next_closed.json()["valid"] is True
    assert next_closed.json()["errors"] == []
    assert _office_state(admin, (o1,), uids) == next_closed_state

    # Both closed is valid as well.
    _close_period(admin, o1, "2026-10")
    both_closed_state = _office_state(admin, (o1,), uids)
    both_closed = preview("196")
    assert both_closed.json()["valid"] is True
    assert _office_state(admin, (o1,), uids) == both_closed_state

    # Both open again blocks the correction preview.
    _reopen_period(admin, o1, "2026-10")
    _reopen_period(admin, o1, "2026-11")
    reopened_state = _office_state(admin, (o1,), uids)
    reopened = preview("196")
    assert reopened.json()["valid"] is False
    assert _error_codes(reopened) == ["PERIOD_OPEN"]
    assert _office_state(admin, (o1,), uids) == reopened_state
