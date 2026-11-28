"""PostgreSQL 16 integration tests for B07 directories and custom fields.

T11 coverage on synthetic data: regional contractors, archive and stable references,
typed custom fields, first/next value preconditions and the FIELD_IN_USE race.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.db import limited_runtime_role
from app.main import create_app

PASSWORD = "SecretPass123!"
CSRF_KEY = "synthetic-b07-csrf-key-0123456789"
PATCH_ENTRY = "PATCH /directories/{key}/entries/{id}"
ARCHIVE_ENTRY = "POST /directories/{key}/entries/{id}/archive"
PATCH_FIELD = "PATCH /custom-fields/{id}"
ARCHIVE_FIELD = "POST /custom-fields/{id}/archive"


@pytest.fixture
def b07_env(monkeypatch):
    monkeypatch.setenv("CSRF_HMAC_KEY", CSRF_KEY)
    app_url = os.environ.get("DATABASE_URL")
    admin_url = os.environ.get("MIGRATION_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.fail("DATABASE_URL and MIGRATION_DATABASE_URL are required")
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    app_engine = create_engine(app_url, pool_pre_ping=True)
    suffix = secrets.token_hex(4)

    reg1 = 7000 + int(suffix[:3], 16) % 900
    reg2 = reg1 + 1
    org_id = f"org_{suffix}"
    zone_id = f"zone_{suffix}"

    o1 = f"br1_{suffix}"
    o2 = f"br2_{suffix}"
    o3 = f"br3_{suffix}"
    o_closed = f"brc_{suffix}"

    u_r = f"ur_{suffix}"
    u_rn = f"urn_{suffix}"
    u_a = f"ua_{suffix}"
    u_e = f"ue_{suffix}"
    u_m = f"um_{suffix}"
    u_z = f"uz_{suffix}"
    users = [u_r, u_rn, u_a, u_e, u_m, u_z]

    from argon2 import PasswordHasher

    pw_hash = PasswordHasher().hash(PASSWORD)

    with admin_engine.begin() as conn:
        assert limited_runtime_role(conn, app_engine.url.username) is True
        conn.execute(
            text(
                "INSERT INTO regions(region_code, name, center_city) "
                "VALUES (:r1, :n1, 'C1'), (:r2, :n2, 'C2')"
            ),
            {"r1": reg1, "n1": f"Reg1_{suffix}", "r2": reg2, "n2": f"Reg2_{suffix}"},
        )
        conn.execute(
            text("INSERT INTO organizations(id, name) VALUES (:oid, :name)"),
            {"oid": org_id, "name": f"Org_{suffix}"},
        )
        conn.execute(
            text("INSERT INTO service_zones(id, name) VALUES (:zid, :name)"),
            {"zid": zone_id, "name": f"Zone_{suffix}"},
        )
        conn.execute(
            text("""
                INSERT INTO offices(office_id, code, name, address, region_code,
                  organization_id, zone_id, type_id, status)
                VALUES
                  (:o1, :c1, :c1, 'Alpha 1', :r1, :org, :zone, 'standard', 'active'),
                  (:o2, :c2, :c2, 'Beta 2', :r2, NULL, NULL, 'standard', 'active'),
                  (:o3, :c3, :c3, 'Gamma 3', :r1, NULL, NULL, 'standard', 'active'),
                  (:oc, :cc, :cc, 'Closed 4', :r1, :org, :zone, 'standard', 'closed')
            """),
            {
                "o1": o1,
                "c1": f"C1-{suffix}",
                "o2": o2,
                "c2": f"C2-{suffix}",
                "o3": o3,
                "c3": f"C3-{suffix}",
                "oc": o_closed,
                "cc": f"CC-{suffix}",
                "r1": reg1,
                "r2": reg2,
                "org": org_id,
                "zone": zone_id,
            },
        )
        conn.execute(
            text("""
                INSERT INTO passport_versions(id, office_id, valid_from, area_m2, floors,
                  ceiling_h, status)
                VALUES (:p1, :o1, DATE '2023-01-01', 100, 1, 3, 'approved'),
                       (:pc, :oc, DATE '2023-01-01', 90, 1, 3, 'approved')
            """),
            {"p1": f"pv1_{suffix}", "o1": o1, "pc": f"pvc_{suffix}", "oc": o_closed},
        )
        for kind, scope_id, label in (
            ("region", str(reg1), f"Reg1_{suffix}"),
            ("region", str(reg2), f"Reg2_{suffix}"),
            ("organization", org_id, f"Org_{suffix}"),
            ("zone", zone_id, f"Zone_{suffix}"),
            ("branch", o1, f"C1-{suffix}"),
            ("branch", o2, f"C2-{suffix}"),
            ("branch", o3, f"C3-{suffix}"),
            ("branch", o_closed, f"CC-{suffix}"),
            ("network", "net", "Network"),
        ):
            conn.execute(
                text(
                    "INSERT INTO access_scopes(kind, id, label) VALUES (:k, :i, :l) "
                    "ON CONFLICT (kind, id) DO NOTHING"
                ),
                {"k": kind, "i": scope_id, "l": label},
            )
        for uid in users:
            conn.execute(
                text(
                    "INSERT INTO users(id, full_name, work_email, normalized_email, "
                    "password_hash, status) VALUES (:id, :name, :mail, :mail, :pw, 'active')"
                ),
                {"id": uid, "name": f"User {uid}", "mail": f"{uid}@example.invalid", "pw": pw_hash},
            )
        for aid, uid, role, kind, scope_id in (
            (f"asg_r_{suffix}", u_r, "R", "region", str(reg1)),
            (f"asg_rn_{suffix}", u_rn, "R", "network", "net"),
            (f"asg_a_{suffix}", u_a, "A", "network", "net"),
            (f"asg_e_{suffix}", u_e, "E", "branch", o1),
            (f"asg_m_{suffix}", u_m, "M", "organization", org_id),
            (f"asg_z_{suffix}", u_z, "Z", "zone", zone_id),
        ):
            conn.execute(
                text(
                    "INSERT INTO assignments(id, user_id, role, scope_kind, scope_id, status) "
                    "VALUES (:aid, :uid, :role, :kind, :scope, 'active')"
                ),
                {"aid": aid, "uid": uid, "role": role, "kind": kind, "scope": scope_id},
            )

    environment = {
        "admin": admin_engine,
        "suffix": suffix,
        "reg1": reg1,
        "reg2": reg2,
        "org_id": org_id,
        "zone_id": zone_id,
        "o1": o1,
        "o2": o2,
        "o3": o3,
        "o_closed": o_closed,
        "u_r": u_r,
        "u_rn": u_rn,
        "u_a": u_a,
        "u_e": u_e,
        "u_m": u_m,
        "u_z": u_z,
    }
    try:
        with TestClient(create_app()) as client:
            environment["client"] = client
            yield environment
    finally:
        with admin_engine.begin() as conn:
            conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
            conn.execute(
                text("DELETE FROM audit_events WHERE actor_id = ANY(:uids)"), {"uids": users}
            )
            conn.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))
            conn.execute(
                text("DELETE FROM idempotency_records WHERE actor_id = ANY(:uids)"),
                {"uids": users},
            )
            conn.execute(text("DELETE FROM sessions WHERE actor_id = ANY(:uids)"), {"uids": users})
            conn.execute(
                text("""
                    DELETE FROM passport_versions WHERE office_id IN
                      (SELECT office_id FROM offices WHERE region_code IN (:r1, :r2))
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("""
                    DELETE FROM office_responsibles WHERE office_id IN
                      (SELECT office_id FROM offices WHERE region_code IN (:r1, :r2))
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("DELETE FROM offices WHERE region_code IN (:r1, :r2)"),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("DELETE FROM dictionary_items WHERE name LIKE :pattern"),
                {"pattern": f"%{suffix}%"},
            )
            conn.execute(
                text("DELETE FROM custom_field_definitions WHERE name LIKE :pattern"),
                {"pattern": f"%{suffix}%"},
            )
            conn.execute(
                text("DELETE FROM assignments WHERE user_id = ANY(:uids)"), {"uids": users}
            )
            conn.execute(text("DELETE FROM users WHERE id = ANY(:uids)"), {"uids": users})
            conn.execute(
                text("DELETE FROM access_scopes WHERE id IN (:o1, :o2, :o3, :oc, :org, :z)"),
                {
                    "o1": o1,
                    "o2": o2,
                    "o3": o3,
                    "oc": o_closed,
                    "org": org_id,
                    "z": zone_id,
                },
            )
            conn.execute(
                text("DELETE FROM access_scopes WHERE id IN (:r1, :r2)"),
                {"r1": str(reg1), "r2": str(reg2)},
            )
            conn.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": org_id})
            conn.execute(text("DELETE FROM service_zones WHERE id = :id"), {"id": zone_id})
            conn.execute(
                text("DELETE FROM regions WHERE region_code IN (:r1, :r2)"),
                {"r1": reg1, "r2": reg2},
            )
        admin_engine.dispose()
        app_engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _login(client: TestClient, user_id: str) -> str:
    response = client.post(
        "/api/v1/session",
        json={"login": f"{user_id}@example.invalid", "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def _idem() -> str:
    return str(uuid.uuid4())


def _code(response) -> str:
    return response.json()["error"]["code"]


def _post_entry(client, csrf, key, payload, idem_key=None, **headers):
    return client.post(
        f"/api/v1/directories/{key}/entries",
        json=payload,
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_key or _idem(), **headers},
    )


def _post_archive_entry(client, csrf, key, entry_id, if_match, reason, idem_key=None):
    return client.post(
        f"/api/v1/directories/{key}/entries/{entry_id}/archive",
        json={"reason": reason},
        headers={
            "X-CSRF-Token": csrf,
            "If-Match": if_match,
            "Idempotency-Key": idem_key or _idem(),
        },
    )


def _post_field(client, csrf, payload, idem_key=None):
    return client.post(
        "/api/v1/custom-fields",
        json=payload,
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_key or _idem()},
    )


def _patch_field(client, csrf, field_id, payload, if_match):
    return client.patch(
        f"/api/v1/custom-fields/{field_id}",
        json=payload,
        headers={"X-CSRF-Token": csrf, "If-Match": if_match},
    )


def _archive_field(client, csrf, field_id, if_match, reason, idem_key=None):
    return client.post(
        f"/api/v1/custom-fields/{field_id}/archive",
        json={"reason": reason},
        headers={
            "X-CSRF-Token": csrf,
            "If-Match": if_match,
            "Idempotency-Key": idem_key or _idem(),
        },
    )


def _put_value(client, csrf, entity_id, field_id, value, reason, **headers):
    return client.put(
        f"/api/v1/entities/branch/{entity_id}/custom-values/{field_id}",
        json={"value": value, "reason": reason},
        headers={"X-CSRF-Token": csrf, **headers},
    )


def _branch_payload(env, code: str, type_id: str, region_id: int) -> dict:
    return {
        "code": code,
        "address": "New address 1",
        "region_id": str(region_id),
        "zone_id": env["zone_id"],
        "organization_id": env["org_id"],
        "type_id": type_id,
        "initial_passport": {
            "effective_from": "2026-01-01",
            "area_m2": "120.00",
            "floors": 1,
            "ceiling_height_m": "3.00",
            "heating_type": "central",
            "wall_material": "brick",
            "windows_type": "double",
            "has_weather_control": False,
        },
        "reason": "B07 type assignment",
    }


def _contractor_payload(env, name: str, region_id: int) -> dict:
    return {
        "name": name,
        "region_id": str(region_id),
        "contact": "+7 000 000-00-00",
        "contract_ref": f"ДГ-{env['suffix']}",
        "reason": "Regional contractor",
    }


def _custom_field_payload(env, entity_type: str, value_type: str, roles: list[str], tag: str):
    return {
        "name": f"{tag} {env['suffix']}",
        "entity_type": entity_type,
        "value_type": value_type,
        "writer_roles": roles,
        "reason": "Custom field",
    }


# ---------------------------------------------------------------------------
# Directories
# ---------------------------------------------------------------------------


def test_b07_directories_scope_catalogue_and_archive(b07_env) -> None:
    client: TestClient = b07_env["client"]
    suf = b07_env["suffix"]
    reg1, reg2 = b07_env["reg1"], b07_env["reg2"]

    csrf = _login(client, b07_env["u_a"])
    catalogue = client.get("/api/v1/directories")
    assert catalogue.status_code == 200, catalogue.text
    assert [item["key"] for item in catalogue.json()["items"]] == sorted(
        ["resource", "type", "equipment", "job", "incident", "contractor"]
    )
    regional = {item["key"]: item["regional"] for item in catalogue.json()["items"]}
    assert regional == {
        "resource": False,
        "type": False,
        "equipment": False,
        "job": False,
        "incident": False,
        "contractor": True,
    }
    editable = {item["key"]: item["editable"] for item in catalogue.json()["items"]}
    assert editable["resource"] is True
    assert editable["contractor"] is False  # A has the technical view only

    first_page = client.get("/api/v1/directories", params={"limit": "2"})
    assert first_page.status_code == 200
    assert len(first_page.json()["items"]) == 2
    cursor = first_page.json()["next_cursor"]
    assert cursor is not None
    second_page = client.get("/api/v1/directories", params={"limit": "2", "cursor": cursor})
    assert {item["key"] for item in second_page.json()["items"]}.isdisjoint(
        {item["key"] for item in first_page.json()["items"]}
    )
    assert client.get("/api/v1/directories", params={"limit": "201"}).status_code == 400
    assert client.get("/api/v1/directories", params={"cursor": "not a cursor"}).status_code == 400

    # Registry type filter is served from the dictionary seeded by the migration.
    types = client.get("/api/v1/directories/type/entries")
    assert types.status_code == 200, types.text
    type_names = {item["id"]: item["name"] for item in types.json()["items"]}
    assert type_names["standard"] == "Стандартный"
    assert type_names["flagship"] == "Флагманский"
    assert all(item["archived"] is False for item in types.json()["items"])

    assert client.get("/api/v1/directories/unknown/entries").status_code == 404
    assert (
        client.get("/api/v1/directories/resource/entries", params={"region_id": "77"}).status_code
        == 400
    )
    assert (
        client.get(
            "/api/v1/directories/contractor/entries", params={"include_archived": "yes"}
        ).status_code
        == 400
    )

    # Resource creation: unit mandatory, family fields only, idempotent replay.
    assert (
        _post_entry(client, csrf, "resource", {"name": f"Тепло {suf}", "reason": "r"}).status_code
        == 422
    )
    assert (
        _post_entry(
            client,
            csrf,
            "resource",
            {"name": f"Тепло {suf}", "unit": "Gcal", "reason": "r", "frequency_days": 30},
        ).status_code
        == 422
    )
    key = _idem()
    created = _post_entry(
        client,
        csrf,
        "resource",
        {"name": f"Тепло {suf}", "unit": "Gcal", "tariff_bands": ["day"], "reason": "r"},
        idem_key=key,
    )
    assert created.status_code == 201, created.text
    assert created.headers["etag"] == '"1"'
    resource = created.json()
    assert resource["key"] == "resource"
    assert resource["unit"] == "Gcal"
    assert resource["tariff_bands"] == ["day"]
    assert resource["allowed_actions"] == [PATCH_ENTRY, ARCHIVE_ENTRY]
    replay = _post_entry(
        client,
        csrf,
        "resource",
        {"name": f"Тепло {suf}", "unit": "Gcal", "tariff_bands": ["day"], "reason": "r"},
        idem_key=key,
    )
    assert replay.status_code == 201
    assert replay.headers["etag"] == created.headers["etag"]
    assert replay.json() == resource
    conflict = _post_entry(
        client,
        csrf,
        "resource",
        {"name": f"Тепло {suf}", "unit": "m3", "tariff_bands": ["day"], "reason": "r"},
        idem_key=key,
    )
    assert conflict.status_code == 409
    assert _code(conflict) == "IDEMPOTENCY_CONFLICT"
    assert (
        client.post(
            "/api/v1/directories/resource/entries",
            json={"name": f"Нет ключа {suf}", "unit": "Gcal", "reason": "r"},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 428
    )
    assert (
        client.post(
            "/api/v1/directories/resource/entries",
            json={"name": f"Нет CSRF {suf}", "unit": "Gcal", "reason": "r"},
            headers={"Idempotency-Key": _idem()},
        ).status_code
        == 403
    )
    job = _post_entry(client, csrf, "job", {"name": f"ТО {suf}", "reason": "r"})
    assert job.status_code == 422
    job = _post_entry(
        client, csrf, "job", {"name": f"ТО {suf}", "frequency_days": 30, "reason": "r"}
    )
    assert job.status_code == 201, job.text
    assert job.json()["frequency_days"] == 30
    assert (
        _post_entry(client, csrf, "contractor", _contractor_payload(b07_env, "A", reg1)).status_code
        == 403
    )

    # Scope applied before pagination: two reg1 entries are visible, the reg2 one is not.
    csrf = _login(client, b07_env["u_r"])
    own = _post_entry(
        client, csrf, "contractor", _contractor_payload(b07_env, f"Первый {suf}", reg1)
    )
    assert own.status_code == 201, own.text
    own_id = own.json()["id"]
    second = _post_entry(
        client, csrf, "contractor", _contractor_payload(b07_env, f"Второй {suf}", reg1)
    )
    assert second.status_code == 201, second.text
    other_region = _post_entry(
        client, csrf, "contractor", _contractor_payload(b07_env, f"Чужой {suf}", reg2)
    )
    assert other_region.status_code == 403
    assert _code(other_region) == "SCOPE_FORBIDDEN"
    missing_region = _contractor_payload(b07_env, f"Нет региона {suf}", reg2)
    missing_region["region_id"] = "999999"
    assert _post_entry(client, csrf, "contractor", missing_region).status_code == 422
    incomplete = _contractor_payload(b07_env, f"Без договора {suf}", reg1)
    del incomplete["contract_ref"]
    assert _post_entry(client, csrf, "contractor", incomplete).status_code == 422
    assert (
        _post_entry(
            client, csrf, "resource", {"name": f"Чужой ресурс {suf}", "unit": "kWh", "reason": "r"}
        ).status_code
        == 403
    )

    network = _login(client, b07_env["u_rn"])
    foreign = _post_entry(
        client, network, "contractor", _contractor_payload(b07_env, f"Сетевой {suf}", reg2)
    )
    assert foreign.status_code == 201, foreign.text
    foreign_id = foreign.json()["id"]

    # Regional lists: E/M/Z see contractors of regions of their visible offices.
    _login(client, b07_env["u_e"])
    employee_items = client.get("/api/v1/directories/contractor/entries")
    assert employee_items.status_code == 200
    assert {item["region_id"] for item in employee_items.json()["items"]} == {str(reg1)}
    assert {own_id, second.json()["id"]} <= {item["id"] for item in employee_items.json()["items"]}
    assert (
        client.get(
            "/api/v1/directories/contractor/entries", params={"region_id": str(reg2)}
        ).status_code
        == 403
    )
    filtered = client.get("/api/v1/directories/contractor/entries", params={"region_id": str(reg1)})
    assert filtered.status_code == 200
    assert all(item["region_id"] == str(reg1) for item in filtered.json()["items"])

    _login(client, b07_env["u_m"])
    manager_items = client.get("/api/v1/directories/contractor/entries")
    assert {item["region_id"] for item in manager_items.json()["items"]} == {str(reg1)}
    _login(client, b07_env["u_z"])
    zone_items = client.get("/api/v1/directories/contractor/entries")
    assert {item["region_id"] for item in zone_items.json()["items"]} == {str(reg1)}

    _login(client, b07_env["u_a"])
    admin_items = client.get("/api/v1/directories/contractor/entries")
    assert {str(reg1), str(reg2)} <= {item["region_id"] for item in admin_items.json()["items"]}
    assert all(item["allowed_actions"] == [] for item in admin_items.json()["items"])

    # Pagination inside the scoped regional list.
    scoped = client.get("/api/v1/directories/contractor/entries", params={"limit": "1", "q": suf})
    assert scoped.status_code == 200
    assert len(scoped.json()["items"]) == 1
    assert scoped.json()["next_cursor"] is not None
    rest = client.get(
        "/api/v1/directories/contractor/entries",
        params={"limit": "1", "q": suf, "cursor": scoped.json()["next_cursor"]},
    )
    assert rest.status_code == 200
    assert rest.json()["items"][0]["id"] != scoped.json()["items"][0]["id"]

    # R(region) cannot see or patch the reg2 entry, but sees identical 404s.
    csrf = _login(client, b07_env["u_r"])
    hidden = client.patch(
        f"/api/v1/directories/contractor/entries/{foreign_id}",
        json={"name": f"Скрытый {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    absent = client.patch(
        "/api/v1/directories/contractor/entries/does-not-exist",
        json={"name": f"Нет {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert hidden.status_code == absent.status_code == 404
    assert _code(hidden) == _code(absent) == "NOT_FOUND"

    # PATCH preconditions, scope of both the current and the requested region.
    no_match = client.patch(
        f"/api/v1/directories/contractor/entries/{own_id}",
        json={"name": f"Без версии {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf},
    )
    assert no_match.status_code == 428
    bad_match = client.patch(
        f"/api/v1/directories/contractor/entries/{own_id}",
        json={"name": f"Плохой ETag {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": "1"},
    )
    assert bad_match.status_code == 400
    stale = client.patch(
        f"/api/v1/directories/contractor/entries/{own_id}",
        json={"name": f"Старый {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"9"'},
    )
    assert stale.status_code == 412
    assert _code(stale) == "VERSION_CONFLICT"
    moved_out = client.patch(
        f"/api/v1/directories/contractor/entries/{own_id}",
        json={"region_id": str(reg2), "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert moved_out.status_code == 403
    assert _code(moved_out) == "SCOPE_FORBIDDEN"
    patched = client.patch(
        f"/api/v1/directories/contractor/entries/{own_id}",
        json={"name": f"Обновлён {suf}", "contact": "+7 111", "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    assert patched.headers["etag"] == '"2"'
    assert patched.json()["name"] == f"Обновлён {suf}"
    assert patched.json()["contact"] == "+7 111"
    inapplicable = client.patch(
        f"/api/v1/directories/contractor/entries/{own_id}",
        json={"unit": "kWh", "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"2"'},
    )
    assert inapplicable.status_code == 422

    # Archive keeps stable references, hides the entry from the default list and replays.
    archive_key = _idem()
    archived = _post_archive_entry(
        client, csrf, "contractor", own_id, '"2"', "Архив", idem_key=archive_key
    )
    assert archived.status_code == 200, archived.text
    assert archived.headers["etag"] == '"3"'
    assert archived.json()["archived"] is True
    assert archived.json()["allowed_actions"] == []
    hidden_default = client.get("/api/v1/directories/contractor/entries")
    assert own_id not in {item["id"] for item in hidden_default.json()["items"]}
    with_archived = client.get(
        "/api/v1/directories/contractor/entries", params={"include_archived": "true"}
    )
    assert own_id in {item["id"] for item in with_archived.json()["items"]}
    assert (
        _post_archive_entry(client, csrf, "contractor", own_id, '"3"', "Ещё раз").status_code == 409
    )

    # Replay survives a version that moved on, returning the first status, body and ETag.
    with b07_env["admin"].begin() as db:
        db.execute(
            text("UPDATE dictionary_items SET version = version + 1 WHERE id = :id"),
            {"id": own_id},
        )
    replay_archive = _post_archive_entry(
        client, csrf, "contractor", own_id, '"2"', "Архив", idem_key=archive_key
    )
    assert replay_archive.status_code == 200
    assert replay_archive.headers["etag"] == archived.headers["etag"]
    assert replay_archive.json() == archived.json()

    patched_archived = client.patch(
        f"/api/v1/directories/contractor/entries/{own_id}",
        json={"name": f"После архива {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"4"'},
    )
    assert patched_archived.status_code == 409
    assert _code(patched_archived) == "ENTRY_ARCHIVED"

    with b07_env["admin"].connect() as db:
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE entity_id = :id AND reason = 'Архив'"
                ),
                {"id": own_id},
            )
            == 1
        )


def test_b07_branch_type_requires_active_dictionary_entry(b07_env) -> None:
    client: TestClient = b07_env["client"]
    suf = b07_env["suffix"]
    reg1 = b07_env["reg1"]

    csrf_a = _login(client, b07_env["u_a"])
    # A fresh office type is created, used by a card and then archived.
    created_type = _post_entry(client, csrf_a, "type", {"name": f"Тип {suf}", "reason": "r"})
    assert created_type.status_code == 201, created_type.text
    type_id = created_type.json()["id"]
    assert created_type.json()["name"] == f"Тип {suf}"

    csrf_r = _login(client, b07_env["u_r"])
    branch = client.post(
        "/api/v1/branches",
        json=_branch_payload(b07_env, f"TYPE-{suf}", type_id, reg1),
        headers={"X-CSRF-Token": csrf_r, "Idempotency-Key": _idem()},
    )
    assert branch.status_code == 201, branch.text
    branch_id = branch.json()["id"]
    assert branch.json()["type"] == {"id": type_id, "label": f"Тип {suf}"}

    csrf_a = _login(client, b07_env["u_a"])
    archived = _post_archive_entry(client, csrf_a, "type", type_id, '"1"', "Тип устарел")
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived"] is True

    csrf_r = _login(client, b07_env["u_r"])

    # Archived types leave the standard choice list but keep existing references.
    default_types = client.get("/api/v1/directories/type/entries")
    assert type_id not in {item["id"] for item in default_types.json()["items"]}
    all_types = client.get("/api/v1/directories/type/entries", params={"include_archived": "true"})
    assert type_id in {item["id"] for item in all_types.json()["items"]}
    card = client.get(f"/api/v1/branches/{branch_id}")
    assert card.status_code == 200, card.text
    assert card.json()["type"] == {"id": type_id, "label": f"Тип {suf}"}
    registry_filter = client.get("/api/v1/branches", params={"type_id": type_id})
    assert branch_id in {item["id"] for item in registry_filter.json()["items"]}

    # A new assignment of the archived type is rejected.
    rejected = client.post(
        "/api/v1/branches",
        json=_branch_payload(b07_env, f"OLD-{suf}", type_id, reg1),
        headers={"X-CSRF-Token": csrf_r, "Idempotency-Key": _idem()},
    )
    assert rejected.status_code == 422, rejected.text
    assert _code(rejected) == "VALIDATION_ERROR"
    unknown = client.post(
        "/api/v1/branches",
        json=_branch_payload(b07_env, f"UNK-{suf}", f"missing_{suf}", reg1),
        headers={"X-CSRF-Token": csrf_r, "Idempotency-Key": _idem()},
    )
    assert unknown.status_code == 422

    # The seeded standard type still names existing cards.
    standard = client.get(f"/api/v1/branches/{b07_env['o1']}")
    assert standard.status_code == 200
    assert standard.json()["type"] == {"id": "standard", "label": "Стандартный"}
    standard_filter = client.get("/api/v1/branches", params={"type_id": "standard"})
    assert b07_env["o1"] in {item["id"] for item in standard_filter.json()["items"]}


# ---------------------------------------------------------------------------
# Field definitions
# ---------------------------------------------------------------------------


def test_b07_custom_field_definition_lifecycle(b07_env) -> None:
    client: TestClient = b07_env["client"]
    suf = b07_env["suffix"]

    # Every current cookie context may read; only A may write.
    _login(client, b07_env["u_e"])
    assert client.get("/api/v1/custom-fields").status_code == 200
    csrf_e = _login(client, b07_env["u_e"])
    denied = _post_field(
        client, csrf_e, _custom_field_payload(b07_env, "branch", "date", ["Z"], f"Поле {suf}")
    )
    assert denied.status_code == 403

    csrf = _login(client, b07_env["u_a"])
    missing_roles = client.post(
        "/api/v1/custom-fields",
        json={
            "name": f"Без ролей {suf}",
            "entity_type": "branch",
            "value_type": "date",
            "reason": "r",
        },
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
    )
    assert missing_roles.status_code == 422
    bad_entity = _post_field(
        client, csrf, _custom_field_payload(b07_env, "meter", "date", ["Z"], f"Плохо {suf}")
    )
    assert bad_entity.status_code == 422
    bad_roles = _post_field(
        client, csrf, _custom_field_payload(b07_env, "branch", "date", ["A"], f"Роли {suf}")
    )
    assert bad_roles.status_code == 422
    unknown = client.get("/api/v1/custom-fields", params={"entity_type": "meter"})
    assert unknown.status_code == 400

    key = _idem()
    created = _post_field(
        client,
        csrf,
        _custom_field_payload(b07_env, "branch", "date", ["Z"], f"Дата {suf}"),
        idem_key=key,
    )
    assert created.status_code == 201, created.text
    assert created.headers["etag"] == '"1"'
    field = created.json()
    assert field["entity_type"] == "branch"
    assert field["value_type"] == "date"
    assert field["writer_roles"] == ["Z"]
    assert field["archived"] is False
    assert field["has_values"] is False
    assert field["allowed_actions"] == [PATCH_FIELD, ARCHIVE_FIELD]
    replay = _post_field(
        client,
        csrf,
        _custom_field_payload(b07_env, "branch", "date", ["Z"], f"Дата {suf}"),
        idem_key=key,
    )
    assert replay.status_code == 201
    assert replay.json() == field
    field_id = field["id"]

    branch_fields = client.get("/api/v1/custom-fields", params={"entity_type": "branch"})
    assert field_id in {item["id"] for item in branch_fields.json()["items"]}
    equipment_fields = client.get("/api/v1/custom-fields", params={"entity_type": "equipment"})
    assert field_id not in {item["id"] for item in equipment_fields.json()["items"]}

    no_match = client.patch(
        f"/api/v1/custom-fields/{field_id}",
        json={"name": f"Без версии {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf},
    )
    assert no_match.status_code == 428
    stale = _patch_field(client, csrf, field_id, {"name": f"Старое {suf}", "reason": "r"}, '"9"')
    assert stale.status_code == 412
    updated = _patch_field(
        client,
        csrf,
        field_id,
        {"name": f"Обновлено {suf}", "writer_roles": ["Z", "E"], "reason": "r"},
        '"1"',
    )
    assert updated.status_code == 200, updated.text
    assert updated.headers["etag"] == '"2"'
    assert updated.json()["name"] == f"Обновлено {suf}"
    assert updated.json()["writer_roles"] == ["Z", "E"]
    assert updated.json()["version"] == 2
    assert updated.json()["allowed_actions"] == [PATCH_FIELD, ARCHIVE_FIELD]

    csrf_r = _login(client, b07_env["u_r"])
    assert (
        client.patch(
            f"/api/v1/custom-fields/{field_id}",
            json={"name": f"Чужое {suf}", "reason": "r"},
            headers={"X-CSRF-Token": csrf_r, "If-Match": '"2"'},
        ).status_code
        == 403
    )

    archive_key = _idem()
    csrf = _login(client, b07_env["u_a"])
    archived = _archive_field(
        client, csrf, field_id, '"2"', "Больше не нужно", idem_key=archive_key
    )
    assert archived.status_code == 200, archived.text
    assert archived.headers["etag"] == '"3"'
    assert archived.json()["archived"] is True
    assert archived.json()["allowed_actions"] == []
    default_list = client.get("/api/v1/custom-fields", params={"entity_type": "branch"})
    assert field_id not in {item["id"] for item in default_list.json()["items"]}
    full_list = client.get(
        "/api/v1/custom-fields", params={"entity_type": "branch", "include_archived": "true"}
    )
    assert field_id in {item["id"] for item in full_list.json()["items"]}
    assert (
        _patch_field(
            client, csrf, field_id, {"name": f"Архив {suf}", "reason": "r"}, '"3"'
        ).status_code
        == 409
    )
    assert _archive_field(client, csrf, field_id, '"3"', "Повтор").status_code == 409
    replay_archive = _archive_field(
        client, csrf, field_id, '"2"', "Больше не нужно", idem_key=archive_key
    )
    assert replay_archive.status_code == 200
    assert replay_archive.json() == archived.json()


# ---------------------------------------------------------------------------
# Custom values
# ---------------------------------------------------------------------------


def test_b07_custom_values_branch_lifecycle(b07_env) -> None:
    client: TestClient = b07_env["client"]
    suf = b07_env["suffix"]
    o1 = b07_env["o1"]

    csrf = _login(client, b07_env["u_a"])
    date_field = _post_field(
        client, csrf, _custom_field_payload(b07_env, "branch", "date", ["Z"], f"Дата {suf}")
    ).json()
    number_field = _post_field(
        client, csrf, _custom_field_payload(b07_env, "branch", "number", ["Z"], f"Число {suf}")
    ).json()
    text_field = _post_field(
        client, csrf, _custom_field_payload(b07_env, "branch", "text", ["E"], f"Текст {suf}")
    ).json()
    boolean_field = _post_field(
        client, csrf, _custom_field_payload(b07_env, "branch", "boolean", ["E"], f"Флаг {suf}")
    ).json()
    ticket_field = _post_field(
        client, csrf, _custom_field_payload(b07_env, "ticket", "text", ["E"], f"Заявка {suf}")
    ).json()

    csrf_z = _login(client, b07_env["u_z"])
    values = client.get(f"/api/v1/entities/branch/{o1}/custom-values")
    assert values.status_code == 200, values.text
    by_id = {item["field"]["id"]: item for item in values.json()["items"]}
    for field in (date_field, number_field, text_field, boolean_field):
        assert by_id[field["id"]]["value"] is None
        assert by_id[field["id"]]["version"] is None
    assert by_id[date_field["id"]]["can_write"] is True
    assert by_id[number_field["id"]]["can_write"] is True
    assert by_id[text_field["id"]]["can_write"] is False
    assert by_id[boolean_field["id"]]["can_write"] is False
    assert ticket_field["id"] not in by_id

    no_precondition = _put_value(client, csrf_z, o1, date_field["id"], "2026-11-26", "Первая дата")
    assert no_precondition.status_code == 428
    assert _code(no_precondition) == "PRECONDITION_REQUIRED"
    no_csrf = client.put(
        f"/api/v1/entities/branch/{o1}/custom-values/{date_field['id']}",
        json={"value": "2026-11-26", "reason": "r"},
        headers={"If-None-Match": "*"},
    )
    assert no_csrf.status_code == 403
    assert _code(no_csrf) == "CSRF_INVALID"
    both = _put_value(
        client,
        csrf_z,
        o1,
        date_field["id"],
        "2026-11-26",
        "r",
        **{"If-None-Match": "*", "If-Match": '"1"'},
    )
    assert both.status_code == 400

    first = _put_value(
        client,
        csrf_z,
        o1,
        date_field["id"],
        "2026-11-26",
        "Первая дата",
        **{"If-None-Match": "*"},
    )
    assert first.status_code == 200, first.text
    assert first.headers["etag"] == '"1"'
    assert first.json() == {"field_id": date_field["id"], "value": "2026-11-26", "version": 1}
    repeated_first = _put_value(
        client, csrf_z, o1, date_field["id"], "2026-11-27", "r", **{"If-None-Match": "*"}
    )
    assert repeated_first.status_code == 412
    assert _code(repeated_first) == "VERSION_CONFLICT"
    replaced = _put_value(
        client, csrf_z, o1, date_field["id"], "2026-11-27", "Вторая дата", **{"If-Match": '"1"'}
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.headers["etag"] == '"2"'
    assert replaced.json()["version"] == 2
    stale = _put_value(
        client, csrf_z, o1, date_field["id"], "2026-11-28", "r", **{"If-Match": '"1"'}
    )
    assert stale.status_code == 412
    absent_with_match = _put_value(
        client, csrf_z, o1, number_field["id"], "42.50", "r", **{"If-Match": '"1"'}
    )
    assert absent_with_match.status_code == 412

    number_first = _put_value(
        client, csrf_z, o1, number_field["id"], "42.50", "Число", **{"If-None-Match": "*"}
    )
    assert number_first.status_code == 200, number_first.text
    assert number_first.json()["version"] == 1
    independent = client.get(f"/api/v1/entities/branch/{o1}/custom-values")
    after = {item["field"]["id"]: item for item in independent.json()["items"]}
    assert after[date_field["id"]]["value"] == "2026-11-27"
    assert after[date_field["id"]]["version"] == 2
    assert after[number_field["id"]]["value"] == "42.50"
    assert after[number_field["id"]]["version"] == 1
    assert after[date_field["id"]]["field"]["has_values"] is True
    assert after[date_field["id"]]["can_write"] is True

    for field_id, value in (
        (number_field["id"], 42.5),
        (number_field["id"], "NaN"),
        (number_field["id"], "1e3"),
        (number_field["id"], "42,5"),
    ):
        invalid = _put_value(client, csrf_z, o1, field_id, value, "r", **{"If-Match": '"1"'})
        assert invalid.status_code == 422, invalid.text
    invalid_date = _put_value(
        client, csrf_z, o1, date_field["id"], "2026-02-30", "r", **{"If-Match": '"2"'}
    )
    assert invalid_date.status_code == 422

    csrf_e = _login(client, b07_env["u_e"])
    employee_values = client.get(f"/api/v1/entities/branch/{o1}/custom-values")
    employee_items = {item["field"]["id"]: item for item in employee_values.json()["items"]}
    assert employee_items[date_field["id"]]["value"] == "2026-11-27"
    assert employee_items[date_field["id"]]["can_write"] is False
    assert (
        _put_value(
            client, csrf_e, o1, date_field["id"], "2026-11-29", "r", **{"If-Match": '"2"'}
        ).status_code
        == 403
    )
    text_first = _put_value(
        client, csrf_e, o1, text_field["id"], "Привет", "Текст", **{"If-None-Match": "*"}
    )
    assert text_first.status_code == 200, text_first.text
    assert (
        _put_value(
            client, csrf_e, o1, boolean_field["id"], 1, "r", **{"If-None-Match": "*"}
        ).status_code
        == 422
    )
    assert (
        _put_value(
            client, csrf_e, o1, boolean_field["id"], "true", "r", **{"If-None-Match": "*"}
        ).status_code
        == 422
    )
    boolean_first = _put_value(
        client, csrf_e, o1, boolean_field["id"], True, "Флаг", **{"If-None-Match": "*"}
    )
    assert boolean_first.status_code == 200, boolean_first.text
    assert boolean_first.json()["value"] is True

    # Hidden and absent parents share 404, and unsupported parent schemas are absent.
    csrf_z = _login(client, b07_env["u_z"])
    assert client.get(f"/api/v1/entities/branch/{b07_env['o2']}/custom-values").status_code == 404
    assert (
        _put_value(
            client,
            csrf_z,
            b07_env["o2"],
            date_field["id"],
            "2026-11-30",
            "r",
            **{"If-None-Match": "*"},
        ).status_code
        == 404
    )
    assert client.get("/api/v1/entities/equipment/any/custom-values").status_code == 404
    assert (
        _put_value(
            client, csrf_z, o1, ticket_field["id"], "x", "r", **{"If-None-Match": "*"}
        ).status_code
        == 404
    )
    assert client.get("/api/v1/entities/meter/any/custom-values").status_code == 400

    # The closed branch is readable but not writable.
    closed_values = client.get(f"/api/v1/entities/branch/{b07_env['o_closed']}/custom-values")
    assert closed_values.status_code == 200
    assert all(item["can_write"] is False for item in closed_values.json()["items"])
    assert (
        _put_value(
            client,
            csrf_z,
            b07_env["o_closed"],
            number_field["id"],
            "1",
            "r",
            **{"If-None-Match": "*"},
        ).status_code
        == 409
    )

    # Archiving a filled definition keeps the value, removes write rights and blocks PUT.
    csrf = _login(client, b07_env["u_a"])
    archived = _archive_field(client, csrf, number_field["id"], '"1"', "Число не нужно")
    assert archived.status_code == 200, archived.text
    csrf_z = _login(client, b07_env["u_z"])
    kept = client.get(f"/api/v1/entities/branch/{o1}/custom-values")
    kept_items = {item["field"]["id"]: item for item in kept.json()["items"]}
    assert kept_items[number_field["id"]]["value"] == "42.50"
    assert kept_items[number_field["id"]]["version"] == 1
    assert kept_items[number_field["id"]]["can_write"] is False
    assert kept_items[number_field["id"]]["field"]["archived"] is True
    assert (
        _put_value(
            client, csrf_z, o1, number_field["id"], "43.00", "r", **{"If-Match": '"1"'}
        ).status_code
        == 409
    )

    # One audit record per successful write, with the business reason and principal.
    with b07_env["admin"].connect() as db:
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events "
                    "WHERE entity_id = :id AND entity_type = 'office_custom_value'"
                ),
                {"id": o1},
            )
            == 5
        )
        assert (
            db.scalar(
                text(
                    "SELECT reason FROM audit_events "
                    "WHERE entity_id = :id AND entity_type = 'office_custom_value' "
                    "AND after_state ->> 'field_id' = :fid ORDER BY occurred_at DESC LIMIT 1"
                ),
                {"id": o1, "fid": date_field["id"]},
            )
            == "Вторая дата"
        )


def test_b07_field_in_use_and_first_value_races(b07_env) -> None:
    client: TestClient = b07_env["client"]
    suf = b07_env["suffix"]
    o1 = b07_env["o1"]
    admin = b07_env["admin"]

    csrf = _login(client, b07_env["u_a"])
    field = _post_field(
        client, csrf, _custom_field_payload(b07_env, "branch", "number", ["Z"], f"Занято {suf}")
    ).json()
    csrf_z = _login(client, b07_env["u_z"])
    written = _put_value(
        client, csrf_z, o1, field["id"], "42.50", "Используется", **{"If-None-Match": "*"}
    )
    assert written.status_code == 200, written.text

    csrf = _login(client, b07_env["u_a"])
    blocked_type = _patch_field(
        client, csrf, field["id"], {"value_type": "text", "reason": "r"}, '"1"'
    )
    assert blocked_type.status_code == 409
    assert _code(blocked_type) == "FIELD_IN_USE"
    blocked_entity = _patch_field(
        client, csrf, field["id"], {"entity_type": "equipment", "reason": "r"}, '"1"'
    )
    assert blocked_entity.status_code == 409
    renamed = _patch_field(
        client, csrf, field["id"], {"name": f"Занято-2 {suf}", "reason": "r"}, '"1"'
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["has_values"] is True

    # Race: a type change against the first value write. Either the type change sees
    # the value (FIELD_IN_USE) or the write is re-validated against the new type.
    race_field = _post_field(
        client, csrf, _custom_field_payload(b07_env, "branch", "number", ["Z"], f"Гонка {suf}")
    ).json()
    barrier = threading.Barrier(2)

    def change_type():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b07_env["u_a"])
            barrier.wait(timeout=10)
            return race_client.patch(
                f"/api/v1/custom-fields/{race_field['id']}",
                json={"value_type": "boolean", "reason": "Смена типа в гонке"},
                headers={"X-CSRF-Token": token, "If-Match": '"1"'},
            )

    def write_value():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b07_env["u_z"])
            barrier.wait(timeout=10)
            return race_client.put(
                f"/api/v1/entities/branch/{o1}/custom-values/{race_field['id']}",
                json={"value": "42.50", "reason": "Первое значение в гонке"},
                headers={"X-CSRF-Token": token, "If-None-Match": "*"},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        patch_future = pool.submit(change_type)
        put_future = pool.submit(write_value)
        patch_response = patch_future.result(timeout=30)
        put_response = put_future.result(timeout=30)

    assert {patch_response.status_code, put_response.status_code} in ({200, 409}, {200, 422})
    with admin.connect() as db:
        value_type = db.scalar(
            text("SELECT value_type FROM custom_field_definitions WHERE id = :id"),
            {"id": race_field["id"]},
        )
        stored = db.scalar(
            text("SELECT custom -> :fid FROM offices WHERE office_id = :oid"),
            {"fid": race_field["id"], "oid": o1},
        )
    if patch_response.status_code == 200:
        assert put_response.status_code == 422
        assert value_type == "boolean"
        assert stored is None
    else:
        assert patch_response.status_code == 409
        assert _code(patch_response) == "FIELD_IN_USE"
        assert put_response.status_code == 200
        assert value_type == "number"
        assert stored is not None and stored["value"] == "42.50"

    # Race: two simultaneous first PUTs — exactly one insert, one 412 and one audit row.
    first_field = _post_field(
        client,
        _login(client, b07_env["u_a"]),
        _custom_field_payload(b07_env, "branch", "date", ["Z"], f"Первый {suf}"),
    ).json()
    barrier = threading.Barrier(2)

    def first_write(value: str):
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b07_env["u_z"])
            barrier.wait(timeout=10)
            return race_client.put(
                f"/api/v1/entities/branch/{o1}/custom-values/{first_field['id']}",
                json={"value": value, "reason": "Первый PUT в гонке"},
                headers={"X-CSRF-Token": token, "If-None-Match": "*"},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(first_write, value) for value in ("2026-11-26", "2026-11-27")]
        responses = [future.result(timeout=30) for future in futures]

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 412], [response.text for response in responses]
    with admin.connect() as db:
        stored = db.scalar(
            text("SELECT custom -> :fid FROM offices WHERE office_id = :oid"),
            {"fid": first_field["id"], "oid": o1},
        )
        assert stored is not None
        assert stored["version"] == 1
        assert stored["value"] in {"2026-11-26", "2026-11-27"}
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events "
                    "WHERE entity_id = :oid AND after_state ->> 'field_id' = :fid"
                ),
                {"oid": o1, "fid": first_field["id"]},
            )
            == 1
        )


def test_b07_demo_type_dictionary_for_registry_filter(monkeypatch) -> None:
    """Requirement 3: the G1 demo stand serves its registry type options."""
    if not os.environ.get("DEMO_DATABASE_URL"):
        pytest.fail("DEMO_DATABASE_URL is required for B07 demo HTTP integration")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("CSRF_HMAC_KEY", CSRF_KEY)

    with TestClient(create_app()) as client:
        session = client.post("/api/v1/demo/session", json={"persona_id": "demo_e"})
        assert session.status_code == 200, session.text
        types = client.get("/api/v1/directories/type/entries")
        assert types.status_code == 200, types.text
        names = {item["id"]: item["name"] for item in types.json()["items"]}
        assert names["standard"] == "Стандартный"
        assert all(item["key"] == "type" for item in types.json()["items"])

        registry = client.get("/api/v1/branches", params={"type_id": "standard"})
        assert registry.status_code == 200
        assert {branch["id"] for branch in registry.json()["items"]} == {"1201"}
        switched = client.put(
            "/api/v1/session/context",
            json={"context_id": "a:a_demo_e_zone"},
            headers={"X-CSRF-Token": session.json()["csrf_token"]},
        )
        assert switched.status_code == 200, switched.text
        registry = client.get("/api/v1/branches", params={"type_id": "standard"})
        assert {branch["id"] for branch in registry.json()["items"]} == {"1201", "1202"}
        card = client.get("/api/v1/branches/1201")
        assert card.status_code == 200
        assert card.json()["type"] == {"id": "standard", "label": "Стандартный"}


def test_b07_r1_type_archive_and_office_creation_are_serialized(b07_env) -> None:
    """B07-R1: archive vs. POST /branches must not leave an office on an archived type."""
    client: TestClient = b07_env["client"]
    admin = b07_env["admin"]
    suf = b07_env["suffix"]
    reg1 = b07_env["reg1"]

    def create_type(tag: str) -> dict:
        csrf = _login(client, b07_env["u_a"])
        response = _post_entry(client, csrf, "type", {"name": f"{tag} {suf}", "reason": "r"})
        assert response.status_code == 201, response.text
        return response.json()

    def archive_type(type_id: str, reason: str):
        csrf = _login(client, b07_env["u_a"])
        return _post_archive_entry(client, csrf, "type", type_id, '"1"', reason)

    # Deterministic direction 1: the archive wins and the creation is rejected.
    archived_first = create_type(f"Архив-первый {suf}")
    assert archive_type(archived_first["id"], "архив раньше").status_code == 200
    csrf_r = _login(client, b07_env["u_r"])
    rejected = client.post(
        "/api/v1/branches",
        json=_branch_payload(b07_env, f"AR1-{suf}", archived_first["id"], reg1),
        headers={"X-CSRF-Token": csrf_r, "Idempotency-Key": _idem()},
    )
    assert rejected.status_code == 422
    assert _code(rejected) == "VALIDATION_ERROR"
    with admin.connect() as db:
        assert not db.scalar(
            text("SELECT EXISTS (SELECT 1 FROM offices WHERE code = :code)"),
            {"code": f"AR1-{suf}"},
        )
        assert not db.scalar(
            text("SELECT EXISTS (SELECT 1 FROM audit_events WHERE after_state ->> 'code' = :code)"),
            {"code": f"AR1-{suf}"},
        )

    # Deterministic direction 2: the creation wins and the later archive keeps the link.
    created_first = create_type(f"Создание-первое {suf}")
    csrf_r = _login(client, b07_env["u_r"])
    key = _idem()
    payload = _branch_payload(b07_env, f"AR2-{suf}", created_first["id"], reg1)
    branch = client.post(
        "/api/v1/branches",
        json=payload,
        headers={"X-CSRF-Token": csrf_r, "Idempotency-Key": key},
    )
    assert branch.status_code == 201, branch.text
    branch_id = branch.json()["id"]
    assert branch.json()["type"] == {"id": created_first["id"], "label": created_first["name"]}
    assert archive_type(created_first["id"], "архив позже").status_code == 200

    csrf_r = _login(client, b07_env["u_r"])
    card = client.get(f"/api/v1/branches/{branch_id}")
    assert card.status_code == 200, card.text
    assert card.json()["type"] == {"id": created_first["id"], "label": created_first["name"]}
    filtered = client.get("/api/v1/branches", params={"type_id": created_first["id"]})
    assert branch_id in {row["id"] for row in filtered.json()["items"]}

    replay = client.post(
        "/api/v1/branches",
        json=payload,
        headers={"X-CSRF-Token": csrf_r, "Idempotency-Key": key},
    )
    assert replay.status_code == 201, replay.text
    assert replay.headers["etag"] == branch.headers["etag"]
    assert replay.json() == branch.json()
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM offices WHERE code = :code"),
                {"code": f"AR2-{suf}"},
            )
            == 1
        )
        assert (
            db.scalar(
                text("SELECT count(*) FROM audit_events WHERE entity_id = :id"),
                {"id": branch_id},
            )
            == 1
        )
        assert (
            db.scalar(
                text("SELECT count(*) FROM idempotency_records WHERE idempotency_key = :key"),
                {"key": uuid.UUID(key)},
            )
            == 1
        )

    # Controlled interleaving: the creation blocks on the type row while that same
    # transaction archives it, so the creation must observe the archived state.
    controlled = create_type(f"Управляемая гонка {suf}")
    started = threading.Event()
    held: dict = {}

    def create_while_locked():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b07_env["u_r"])
            started.set()
            held["response"] = race_client.post(
                "/api/v1/branches",
                json=_branch_payload(b07_env, f"AR4-{suf}", controlled["id"], reg1),
                headers={"X-CSRF-Token": token, "Idempotency-Key": _idem()},
            )

    with admin.begin() as db:
        db.execute(
            text("SELECT 1 FROM dictionary_items WHERE id = :id FOR UPDATE"),
            {"id": controlled["id"]},
        )
        thread = threading.Thread(target=create_while_locked)
        thread.start()
        assert started.wait(timeout=10)
        time.sleep(1.0)
        serialized = thread.is_alive()
        db.execute(
            text(
                "UPDATE dictionary_items SET archived = true, version = version + 1, "
                "updated_at = now() WHERE id = :id"
            ),
            {"id": controlled["id"]},
        )
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert serialized, "POST /branches did not wait for the type row archive"
    blocked = held["response"]
    assert blocked.status_code == 422, blocked.text
    assert _code(blocked) == "VALIDATION_ERROR"
    with admin.connect() as db:
        assert not db.scalar(
            text("SELECT EXISTS (SELECT 1 FROM offices WHERE code = :code)"),
            {"code": f"AR4-{suf}"},
        )
        assert not db.scalar(
            text("SELECT EXISTS (SELECT 1 FROM audit_events WHERE after_state ->> 'code' = :code)"),
            {"code": f"AR4-{suf}"},
        )

    # Simultaneous real commands: whichever commits first, the invariant holds.
    raced = create_type(f"Гонка-тип {suf}")
    barrier = threading.Barrier(2)

    def archive_raced():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b07_env["u_a"])
            barrier.wait(timeout=10)
            return race_client.post(
                f"/api/v1/directories/type/entries/{raced['id']}/archive",
                json={"reason": "Гонка архива"},
                headers={
                    "X-CSRF-Token": token,
                    "If-Match": '"1"',
                    "Idempotency-Key": _idem(),
                },
            )

    def create_raced():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b07_env["u_r"])
            barrier.wait(timeout=10)
            return race_client.post(
                "/api/v1/branches",
                json=_branch_payload(b07_env, f"AR3-{suf}", raced["id"], reg1),
                headers={"X-CSRF-Token": token, "Idempotency-Key": _idem()},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        archive_future = pool.submit(archive_raced)
        create_future = pool.submit(create_raced)
        archive_response = archive_future.result(timeout=30)
        create_response = create_future.result(timeout=30)

    assert archive_response.status_code == 200, archive_response.text
    with admin.connect() as db:
        offices = db.scalar(
            text("SELECT count(*) FROM offices WHERE code = :code"),
            {"code": f"AR3-{suf}"},
        )
        if create_response.status_code == 201:
            created_branch = create_response.json()["id"]
            assert offices == 1
            assert (
                db.scalar(
                    text("SELECT count(*) FROM audit_events WHERE entity_id = :id"),
                    {"id": created_branch},
                )
                == 1
            )
            assert (
                db.scalar(
                    text("SELECT type_id FROM offices WHERE office_id = :id"),
                    {"id": created_branch},
                )
                == raced["id"]
            )
        else:
            assert create_response.status_code == 422
            assert _code(create_response) == "VALIDATION_ERROR"
            assert offices == 0
            assert not db.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM audit_events "
                    "WHERE after_state ->> 'code' = :code)"
                ),
                {"code": f"AR3-{suf}"},
            )


def test_b07_r1_contractor_replay_uses_current_result_scope(b07_env) -> None:
    """B07-R1: a replay is authorised against the stored result's current region."""
    client: TestClient = b07_env["client"]
    admin = b07_env["admin"]
    suf = b07_env["suffix"]
    reg1, reg2 = b07_env["reg1"], b07_env["reg2"]

    # A regional R creates the contractor in its own region.
    csrf_r = _login(client, b07_env["u_r"])
    key = _idem()
    payload = _contractor_payload(b07_env, f"Перенос {suf}", reg1)
    created = _post_entry(client, csrf_r, "contractor", payload, idem_key=key)
    assert created.status_code == 201, created.text
    entry_id = created.json()["id"]
    assert created.headers["etag"] == '"1"'

    # The network R is allowed to move the entry to another region.
    csrf_rn = _login(client, b07_env["u_rn"])
    moved = client.patch(
        f"/api/v1/directories/contractor/entries/{entry_id}",
        json={"region_id": str(reg2), "reason": "Перенос сети"},
        headers={"X-CSRF-Token": csrf_rn, "If-Match": '"1"'},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["region_id"] == str(reg2)

    # The regional initiator no longer owns the stored result.
    csrf_r = _login(client, b07_env["u_r"])
    replay = _post_entry(client, csrf_r, "contractor", payload, idem_key=key)
    assert replay.status_code == 404
    assert _code(replay) == "NOT_FOUND"
    absent = client.patch(
        "/api/v1/directories/contractor/entries/does-not-exist",
        json={"name": f"Нет {suf}", "reason": "r"},
        headers={"X-CSRF-Token": csrf_r, "If-Match": '"1"'},
    )
    assert absent.status_code == 404
    assert _code(absent) == "NOT_FOUND"
    assert client.get("/api/v1/directories/contractor/entries").json()["items"] == []

    # The conflicting-key contract is unchanged even though the result moved.
    conflict = _post_entry(
        client,
        csrf_r,
        "contractor",
        {**payload, "name": f"Другой {suf}"},
        idem_key=key,
    )
    assert conflict.status_code == 409
    assert _code(conflict) == "IDEMPOTENCY_CONFLICT"

    # With preserved access the replay returns the original status, body and ETag.
    csrf_rn = _login(client, b07_env["u_rn"])
    network_key = _idem()
    network_payload = _contractor_payload(b07_env, f"Сетевой перенос {suf}", reg1)
    network_created = _post_entry(
        client, csrf_rn, "contractor", network_payload, idem_key=network_key
    )
    assert network_created.status_code == 201, network_created.text
    network_id = network_created.json()["id"]
    network_moved = client.patch(
        f"/api/v1/directories/contractor/entries/{network_id}",
        json={"region_id": str(reg2), "reason": "Перенос сети"},
        headers={"X-CSRF-Token": csrf_rn, "If-Match": '"1"'},
    )
    assert network_moved.status_code == 200, network_moved.text
    replay_network = _post_entry(
        client, csrf_rn, "contractor", network_payload, idem_key=network_key
    )
    assert replay_network.status_code == 201, replay_network.text
    assert replay_network.headers["etag"] == network_created.headers["etag"]
    assert replay_network.json() == network_created.json()

    # Archive replay still returns the stored result.
    archive_key = _idem()
    archived = _post_archive_entry(
        client, csrf_rn, "contractor", network_id, '"2"', "Архив сети", idem_key=archive_key
    )
    assert archived.status_code == 200, archived.text
    archived_replay = _post_archive_entry(
        client, csrf_rn, "contractor", network_id, '"2"', "Архив сети", idem_key=archive_key
    )
    assert archived_replay.status_code == 200
    assert archived_replay.json() == archived.json()

    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM dictionary_items WHERE name = :name"),
                {"name": network_payload["name"]},
            )
            == 1
        )
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE entity_id = :id AND reason = :reason"
                ),
                {"id": network_id, "reason": network_payload["reason"]},
            )
            == 1
        )
        assert (
            db.scalar(
                text("SELECT region_id FROM dictionary_items WHERE id = :id"),
                {"id": network_id},
            )
            == reg2
        )
