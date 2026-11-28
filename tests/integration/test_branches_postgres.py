"""PostgreSQL 16 integration tests for B06 (branches, passports, lookups, rollback)."""

from __future__ import annotations

import os
import secrets
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.db import limited_runtime_role
from app.main import create_app


@pytest.fixture
def b06_env(monkeypatch):
    monkeypatch.setenv("CSRF_HMAC_KEY", "synthetic-b06-csrf-key-0123456789")
    app_url = os.environ.get("DATABASE_URL")
    admin_url = os.environ.get("MIGRATION_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.fail("DATABASE_URL and MIGRATION_DATABASE_URL are required")
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    app_engine = create_engine(app_url, pool_pre_ping=True)
    suffix = secrets.token_hex(4)

    reg1 = 9000 + int(suffix[:3], 16) % 900
    reg2 = reg1 + 1
    org_id = f"org_{suffix}"
    zone_id = f"zone_{suffix}"
    city_id = f"city_{suffix}"

    oid_1 = f"br1_{suffix}"
    oid_2 = f"br2_{suffix}"
    oid_3 = f"br3_{suffix}"

    u_r = f"u_r_{suffix}"
    u_r_net = f"u_rn_{suffix}"
    u_m = f"u_m_{suffix}"
    u_z = f"u_z_{suffix}"
    u_e1 = f"u_e1_{suffix}"
    u_e2 = f"u_e2_{suffix}"
    u_a = f"u_a_{suffix}"
    users = [u_r, u_r_net, u_m, u_z, u_e1, u_e2, u_a]

    from argon2 import PasswordHasher

    pw_hash = PasswordHasher().hash("SecretPass123!")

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
            text(
                "INSERT INTO climate_cities(city_id, city_name, region_code, valid_from) "
                "VALUES (:cid, 'City1', :r1, '2020-01-01')"
            ),
            {"cid": city_id, "r1": reg1},
        )
        conn.execute(
            text("INSERT INTO organizations(id, name) VALUES (:oid, :name)"),
            {"oid": org_id, "name": f"Org_{suffix}"},
        )
        conn.execute(
            text("INSERT INTO service_zones(id, name) VALUES (:zid, :name)"),
            {"zid": zone_id, "name": f"Zone_{suffix}"},
        )
        # Offices: oid_1 (reg1, org, zone, city_id=NULL), oid_2 (reg2, org), oid_3 (reg1, zone)
        conn.execute(
            text("""
                INSERT INTO offices(office_id, code, name, address, region_code, city_id,
                  organization_id, zone_id, type_id, status, version)
                VALUES
                  (:o1, :c1, :c1, 'Alpha Street 1', :r1, NULL, :org, :zone,
                   'standard', 'active', 1),
                  (:o2, :c2, :c2, 'Beta Street 2', :r2, NULL, :org, NULL,
                   'standard', 'active', 1),
                  (:o3, :c3, :c3, 'Gamma Street 3', :r1, :cid, NULL, :zone,
                   'flagship', 'active', 1)
            """),
            {
                "o1": oid_1,
                "c1": f"C1-{suffix}",
                "o2": oid_2,
                "c2": f"C2-{suffix}",
                "o3": oid_3,
                "c3": f"C3-{suffix}",
                "r1": reg1,
                "r2": reg2,
                "org": org_id,
                "zone": zone_id,
                "cid": city_id,
            },
        )
        conn.execute(
            text("""
                INSERT INTO passport_versions(id, office_id, valid_from, area_m2, floors, ceiling_h,
                  wall_material, windows_type, heating_type, has_itp, has_weather_control, status)
                VALUES
                  (:p1a, :o1, '2022-01-01', 100.0, 1, 3.0, 'brick', 'single',
                   'central', true, false, 'approved'),
                  (:p1b, :o1, '2025-01-01', 150.5, 2, 3.2, 'brick', 'double',
                   'central', false, true, 'approved')
            """),
            {"p1a": f"pv1a_{suffix}", "p1b": f"pv1b_{suffix}", "o1": oid_1},
        )

        # Scopes
        scopes = [
            ("region", str(reg1), f"Reg1_{suffix}"),
            ("region", str(reg2), f"Reg2_{suffix}"),
            ("organization", org_id, f"Org_{suffix}"),
            ("zone", zone_id, f"Zone_{suffix}"),
            ("branch", oid_1, f"C1-{suffix}"),
            ("branch", oid_2, f"C2-{suffix}"),
            ("branch", oid_3, f"C3-{suffix}"),
            ("network", "net", "Network"),
        ]
        for kind, sid, label in scopes:
            conn.execute(
                text(
                    "INSERT INTO access_scopes(kind, id, label) VALUES (:k, :i, :l) "
                    "ON CONFLICT DO NOTHING"
                ),
                {"k": kind, "i": sid, "l": label},
            )

        for uid in users:
            conn.execute(
                text(
                    "INSERT INTO users(id, full_name, work_email, normalized_email, "
                    "password_hash, status) "
                    "VALUES (:id, :name, :mail, :mail, :pw, 'active')"
                ),
                {"id": uid, "name": f"User {uid}", "mail": f"{uid}@example.invalid", "pw": pw_hash},
            )

        assigns = [
            (f"asg_r_{suffix}", u_r, "R", "region", str(reg1)),
            (f"asg_rn_{suffix}", u_r_net, "R", "network", "net"),
            (f"asg_m_{suffix}", u_m, "M", "organization", org_id),
            (f"asg_z_{suffix}", u_z, "Z", "zone", zone_id),
            (f"asg_e1_{suffix}", u_e1, "E", "branch", oid_1),
            (f"asg_e2_{suffix}", u_e2, "E", "branch", oid_2),
            (f"asg_a_{suffix}", u_a, "A", "network", "net"),
            # Multi-context: u_e1 also has Z role
            (f"asg_e1z_{suffix}", u_e1, "Z", "zone", zone_id),
        ]
        for aid, uid, role, skind, sid in assigns:
            conn.execute(
                text(
                    "INSERT INTO assignments(id, user_id, role, scope_kind, scope_id, status) "
                    "VALUES (:aid, :uid, :role, :sk, :si, 'active')"
                ),
                {"aid": aid, "uid": uid, "role": role, "sk": skind, "si": sid},
            )

    try:
        with TestClient(create_app()) as client:
            yield {
                "client": client,
                "admin": admin_engine,
                "suffix": suffix,
                "reg1": reg1,
                "reg2": reg2,
                "org_id": org_id,
                "zone_id": zone_id,
                "oid_1": oid_1,
                "oid_2": oid_2,
                "oid_3": oid_3,
                "u_r": u_r,
                "u_r_net": u_r_net,
                "u_m": u_m,
                "u_z": u_z,
                "u_e1": u_e1,
                "u_e2": u_e2,
                "u_a": u_a,
            }
    finally:
        with admin_engine.begin() as conn:
            conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
            conn.execute(
                text("DELETE FROM audit_events WHERE actor_id = ANY(:uids)"), {"uids": users}
            )
            conn.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))
            conn.execute(
                text("DELETE FROM idempotency_records WHERE actor_id = ANY(:uids)"), {"uids": users}
            )
            conn.execute(text("DELETE FROM sessions WHERE actor_id = ANY(:uids)"), {"uids": users})
            conn.execute(
                text("DELETE FROM office_responsibles WHERE user_id = ANY(:uids)"), {"uids": users}
            )
            conn.execute(
                text("DELETE FROM assignments WHERE user_id = ANY(:uids)"), {"uids": users}
            )
            conn.execute(text("DELETE FROM users WHERE id = ANY(:uids)"), {"uids": users})
            conn.execute(
                text(
                    "DELETE FROM passport_versions WHERE office_id IN "
                    "(SELECT office_id FROM offices WHERE region_code IN (:r1, :r2))"
                ),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("""
                    DELETE FROM access_scopes s USING offices o
                    WHERE s.kind = 'branch' AND s.id = o.office_id
                      AND o.region_code IN (:r1, :r2)
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("DELETE FROM offices WHERE region_code IN (:r1, :r2)"),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(text("DELETE FROM climate_cities WHERE city_id = :cid"), {"cid": city_id})
            conn.execute(
                text("DELETE FROM regions WHERE region_code IN (:r1, :r2)"),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": org_id})
            conn.execute(text("DELETE FROM service_zones WHERE id = :id"), {"id": zone_id})
            conn.execute(
                text(
                    "DELETE FROM access_scopes WHERE id IN (:o1, :o2, :o3, :org, :zone, :r1, :r2)"
                ),
                {
                    "o1": oid_1,
                    "o2": oid_2,
                    "o3": oid_3,
                    "org": org_id,
                    "zone": zone_id,
                    "r1": str(reg1),
                    "r2": str(reg2),
                },
            )
        admin_engine.dispose()
        app_engine.dispose()


def _login(client: TestClient, uid: str) -> str:
    resp = client.post(
        "/api/v1/session",
        json={"login": f"{uid}@example.invalid", "password": "SecretPass123!"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def test_b06_scopes_search_pagination_and_context_switch(b06_env) -> None:
    c: TestClient = b06_env["client"]
    o1, o2, o3 = b06_env["oid_1"], b06_env["oid_2"], b06_env["oid_3"]

    # E sees only own branch
    _login(c, b06_env["u_e1"])
    r = c.get("/api/v1/branches")
    assert r.status_code == 200
    assert [i["id"] for i in r.json()["items"]] == [o1]
    hidden = c.get(f"/api/v1/branches/{o2}")
    absent = c.get("/api/v1/branches/nonexistent")
    assert hidden.status_code == absent.status_code == 404
    assert hidden.json()["error"]["code"] == absent.json()["error"]["code"] == "NOT_FOUND"

    # Context switch from E (o1) to Z (o1, o3)
    csrf = _login(c, b06_env["u_e1"])
    sw = c.put(
        "/api/v1/session/context",
        json={"context_id": f"a:asg_e1z_{b06_env['suffix']}"},
        headers={"X-CSRF-Token": csrf},
    )
    assert sw.status_code == 200
    r_z = c.get("/api/v1/branches")
    assert {i["id"] for i in r_z.json()["items"]} == {o1, o3}

    # M sees org across regions (o1 in reg1, o2 in reg2)
    _login(c, b06_env["u_m"])
    r_m = c.get("/api/v1/branches")
    assert {i["id"] for i in r_m.json()["items"]} == {o1, o2}
    assert r_m.json()["items"][0]["allowed_actions"] == ["PATCH /branches/{id}"]

    # Search and pagination
    p1 = c.get("/api/v1/branches", params={"limit": "1"})
    assert len(p1.json()["items"]) == 1
    assert p1.json()["next_cursor"] is not None
    p2 = c.get("/api/v1/branches", params={"limit": "1", "cursor": p1.json()["next_cursor"]})
    assert len(p2.json()["items"]) == 1
    assert p1.json()["items"][0]["id"] != p2.json()["items"][0]["id"]

    # Search by address
    q_res = c.get("/api/v1/branches", params={"q": "Beta"})
    assert [i["id"] for i in q_res.json()["items"]] == [o2]

    # A sees empty and 404 on card
    _login(c, b06_env["u_a"])
    assert c.get("/api/v1/branches").json()["items"] == []
    assert c.get(f"/api/v1/branches/{o1}").status_code == 404

    _login(c, b06_env["u_r_net"])
    assert {o1, o2, o3} <= {row["id"] for row in c.get("/api/v1/branches").json()["items"]}

    # R(region) sees reg1 (o1, o3) and passport as_of
    _login(c, b06_env["u_r"])
    r_reg = c.get("/api/v1/branches")
    assert {i["id"] for i in r_reg.json()["items"]} == {o1, o3}

    card_2023 = c.get(f"/api/v1/branches/{o1}", params={"as_of": "2023-06-01"})
    assert card_2023.status_code == 200
    assert card_2023.headers.get("etag") == '"1"'
    assert card_2023.json()["passport"]["area_m2"] == "100.0"
    assert card_2023.json()["passport"]["has_weather_control"] is False

    with b06_env["admin"].begin() as db:
        assert db.execute(
            text("""
                SELECT has_itp, has_weather_control FROM passport_versions
                WHERE office_id = :id ORDER BY valid_from
            """),
            {"id": o1},
        ).all() == [(True, False), (False, True)]
        db.execute(
            text("""
                INSERT INTO passport_versions
                    (id, office_id, valid_from, area_m2, floors, ceiling_h)
                VALUES (:future, :id, DATE '2999-01-01', 200, 2, 3)
            """),
            {"id": o1, "future": f"future_{o1}"},
        )

    card_now = c.get(f"/api/v1/branches/{o1}")
    assert card_now.json()["passport"]["area_m2"] == "150.5"
    assert card_now.json()["passport"]["has_weather_control"] is True
    assert card_now.json()["energy_class"] is None
    assert card_now.json()["allowed_actions"] == [
        "POST /branches/{id}/close",
        "POST /branches/{id}/merge",
        "PATCH /branches/{id}",
    ]
    assert c.get("/api/v1/branches?limit=200").status_code == 200


def test_b06_create_patch_close_merge_idempotency_and_rollback(
    b06_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    c: TestClient = b06_env["client"]
    csrf = _login(c, b06_env["u_r"])
    suf = b06_env["suffix"]

    payload = {
        "code": f"NEW-{suf}",
        "address": "New Street 10",
        "region_id": str(b06_env["reg1"]),
        "zone_id": b06_env["zone_id"],
        "organization_id": b06_env["org_id"],
        "type_id": "standard",
        "initial_passport": {
            "effective_from": "2026-01-01",
            "area_m2": "210.00",
            "floors": 2,
            "ceiling_height_m": "3.10",
            "heating_type": "central",
            "wall_material": "brick",
            "windows_type": "double",
            "has_weather_control": True,
        },
        "reason": "Open new office",
    }

    # Artificial failure before commit -> full rollback, then retry with same key succeeds
    idem_key = str(uuid.uuid4())
    import app.branches as branches_mod

    orig_audit = branches_mod.append_audit

    failed_id = None

    def _boom(*args, **kwargs):
        nonlocal failed_id
        failed_id = kwargs["entity_id"]
        orig_audit(*args, **kwargs)
        raise RuntimeError("Simulated DB failure")

    monkeypatch.setattr(branches_mod, "append_audit", _boom)
    failed = c.post(
        "/api/v1/branches",
        json=payload,
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_key},
    )
    assert failed.status_code == 500
    assert failed_id is not None
    with b06_env["admin"].connect() as conn:
        for table, column in (
            ("offices", "office_id"),
            ("access_scopes", "id"),
            ("passport_versions", "office_id"),
            ("audit_events", "entity_id"),
        ):
            assert not conn.scalar(
                text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {column} = :id)"),
                {"id": failed_id},
            )
        assert not conn.scalar(
            text("SELECT EXISTS (SELECT 1 FROM idempotency_records WHERE idempotency_key = :key)"),
            {"key": uuid.UUID(idem_key)},
        )

    monkeypatch.setattr(branches_mod, "append_audit", orig_audit)
    created = c.post(
        "/api/v1/branches",
        json=payload,
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_key},
    )
    assert created.status_code == 201, created.text
    assert created.headers["etag"] == '"1"'
    new_id = created.json()["id"]

    # Replay with same key returns same 201 and does not duplicate audit
    replay = c.post(
        "/api/v1/branches",
        json=payload,
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_key},
    )
    assert replay.status_code == 201
    assert replay.headers["etag"] == created.headers["etag"]
    assert replay.json() == created.json()
    with b06_env["admin"].connect() as conn:
        assert (
            conn.scalar(
                text("SELECT count(*) FROM audit_events WHERE entity_id = :eid"), {"eid": new_id}
            )
            == 1
        )

    # PATCH: M cannot change address (403), R can; responsibles must be active E of the office
    csrf_m = _login(c, b06_env["u_m"])
    o1 = b06_env["oid_1"]
    assert (
        c.patch(
            f"/api/v1/branches/{o1}",
            json={"address": "Illegal", "reason": "test"},
            headers={"X-CSRF-Token": csrf_m, "If-Match": '"1"'},
        ).status_code
        == 403
    )
    assert (
        c.patch(
            f"/api/v1/branches/{o1}",
            json={"reading_owner_id": b06_env["u_e2"], "reason": "wrong branch"},
            headers={"X-CSRF-Token": csrf_m, "If-Match": '"1"'},
        ).status_code
        == 422
    )
    patched = c.patch(
        f"/api/v1/branches/{o1}",
        json={"reading_owner_id": b06_env["u_e1"], "reason": "assign owner"},
        headers={"X-CSRF-Token": csrf_m, "If-Match": '"1"'},
    )
    assert patched.status_code == 200
    assert patched.headers["etag"] == '"2"'
    assert patched.json()["reading_owner"]["id"] == b06_env["u_e1"]

    # Stale If-Match -> 412
    assert (
        c.patch(
            f"/api/v1/branches/{o1}",
            json={"photo_id": "ph1", "reason": "stale"},
            headers={"X-CSRF-Token": csrf_m, "If-Match": '"1"'},
        ).status_code
        == 412
    )

    # Close and Merge by R
    csrf = _login(c, b06_env["u_r"])
    address_change = c.patch(
        f"/api/v1/branches/{new_id}",
        json={"address": "Updated by R", "reason": "correct address"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert address_change.status_code == 200, address_change.text
    assert address_change.json()["address"] == "Updated by R"
    close_path = f"/api/v1/branches/{new_id}/close"
    close_key = str(uuid.uuid4())
    close_headers = {"X-CSRF-Token": csrf, "If-Match": '"2"', "Idempotency-Key": close_key}
    assert (
        c.post(
            close_path, json={"reason": "Closing"}, headers={"Idempotency-Key": close_key}
        ).json()["error"]["code"]
        == "CSRF_INVALID"
    )
    assert (
        c.post(
            close_path,
            json={"reason": "Closing"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": close_key},
        ).status_code
        == 428
    )
    closed = c.post(close_path, json={"reason": "Closing"}, headers=close_headers)
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"
    assert closed.json()["allowed_actions"] == []
    assert c.get(f"/api/v1/branches/{new_id}").json()["status"] == "closed"
    repeated_close = c.post(close_path, json={"reason": "Closing"}, headers=close_headers)
    assert repeated_close.status_code == 200
    assert repeated_close.json() == closed.json()
    with b06_env["admin"].connect() as db:
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE entity_id = :id AND reason = 'Closing'"
                ),
                {"id": new_id},
            )
            == 1
        )

    # Merge o3 into o1 (both active in reg1)
    o3 = b06_env["oid_3"]
    assert (
        c.post(
            f"/api/v1/branches/{o3}/merge",
            json={"target_branch_id": o3, "reason": "self"},
            headers={
                "X-CSRF-Token": csrf,
                "If-Match": '"1"',
                "Idempotency-Key": str(uuid.uuid4()),
            },
        ).status_code
        == 422
    )
    merged = c.post(
        f"/api/v1/branches/{o3}/merge",
        json={"target_branch_id": o1, "reason": "Consolidation"},
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"', "Idempotency-Key": str(uuid.uuid4())},
    )
    assert merged.status_code == 200
    assert merged.json()["status"] == "merged"
    assert merged.json()["merged_into_id"] == o1
    assert c.get(f"/api/v1/branches/{o3}").status_code == 200


@pytest.mark.parametrize("command, status", [("close", "closed"), ("merge", "merged")])
def test_b06_branch_command_replays_original_card(b06_env, command: str, status: str) -> None:
    client = b06_env["client"]
    csrf = _login(client, b06_env["u_r"])
    office_id = b06_env["oid_3"]
    path = f"/api/v1/branches/{office_id}"
    contact = {"channels": [{"label": "Synthetic support", "token_count": 2}]}
    opening_hours = {"windows": [{"day": "Monday", "token_count": 0}]}
    saved_contact = {
        "channels": [
            {**contact["channels"][0], "api_token": "synthetic-token", "password": "synthetic-pass"}
        ],
        "other": {"token_count": "synthetic-secret"},
    }
    saved_hours = {
        "windows": [{**opening_hours["windows"][0], "credentials": {"value": "synthetic-key"}}]
    }
    patched = client.patch(
        path,
        json={
            "contact": saved_contact,
            "opening_hours": saved_hours,
            "reason": "Set branch details",
        },
        headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    key = uuid.uuid4()
    headers = {
        "X-CSRF-Token": csrf,
        "If-Match": patched.headers["etag"],
        "Idempotency-Key": str(key),
    }
    payload = {"reason": "Change branch status"}
    if command == "merge":
        payload["target_branch_id"] = b06_env["oid_1"]

    first = client.post(f"{path}/{command}", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    assert first.headers["etag"] == '"3"'
    card = client.get(path)
    assert card.status_code == 200, card.text
    assert card.headers["etag"] == first.headers["etag"]
    assert card.json()["contact"] == saved_contact
    assert card.json()["opening_hours"] == saved_hours
    assert first.json() == {
        **card.json(),
        "status": status,
        "contact": {**contact, "other": {}},
        "opening_hours": opening_hours,
    }

    # Simulate a later data correction to an inactive branch without rerunning the command.
    with b06_env["admin"].begin() as db:
        db.execute(
            text(
                "UPDATE offices SET address = :address, version = version + 1 WHERE office_id = :id"
            ),
            {"address": "Corrected address", "id": office_id},
        )

    replay = client.post(f"{path}/{command}", json=payload, headers=headers)
    assert replay.status_code == first.status_code
    assert replay.headers["etag"] == first.headers["etag"]
    assert replay.json() == first.json()
    conflict = client.post(
        f"{path}/{command}", json={**payload, "reason": "Different reason"}, headers=headers
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    current = client.get(path)
    assert current.status_code == 200, current.text
    assert current.headers["etag"] == '"4"'
    assert current.json()["address"] == "Corrected address"
    assert current.json()["status"] == status
    with b06_env["admin"].connect() as db:
        assert (
            db.scalar(
                text("SELECT response_body FROM idempotency_records WHERE idempotency_key = :key"),
                {"key": key},
            )
            == first.json()
        )
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE entity_id = :id AND reason = :reason"
                ),
                {"id": office_id, "reason": payload["reason"]},
            )
            == 1
        )


def test_b06_lookups_validation_scope_and_pagination(b06_env) -> None:
    c: TestClient = b06_env["client"]
    _login(c, b06_env["u_a"])
    assert (
        c.get(
            "/api/v1/lookups/scopes",
            params={"kind": "branch", "for_action": "PUT /session/context"},
        ).json()["items"]
        == []
    )
    assert (
        c.get(
            "/api/v1/lookups/scopes",
            params={"kind": "branch", "for_action": "badAction"},
        ).status_code
        == 400
    )
    assert (
        c.get(
            "/api/v1/lookups/scopes",
            params={"kind": "branch", "for_action": "PUT /session/context", "role": "M"},
        ).status_code
        == 400
    )

    options = c.get(
        "/api/v1/lookups/scopes",
        params={
            "kind": "branch",
            "for_action": "POST /users",
            "role": "E",
            "q": b06_env["suffix"],
            "limit": 1,
        },
    )
    assert options.status_code == 200, options.text
    assert options.json()["items"][0]["id"] == b06_env["oid_1"]
    assert set(options.json()["items"][0]) == {"id", "label"}
    assert options.json()["next_cursor"]
    following = c.get(
        "/api/v1/lookups/scopes",
        params={
            "kind": "branch",
            "for_action": "POST /users",
            "role": "E",
            "q": b06_env["suffix"],
            "limit": 1,
            "cursor": options.json()["next_cursor"],
        },
    )
    assert following.json()["items"][0]["id"] == b06_env["oid_2"]
    token_owners = c.get(
        "/api/v1/lookups/people",
        params={"branch_id": b06_env["oid_1"], "for_action": "POST /integration-tokens"},
    )
    assert token_owners.status_code == 200, token_owners.text
    assert {person["id"] for person in token_owners.json()["items"]} == {
        b06_env[key] for key in ("u_e1", "u_r", "u_r_net", "u_m", "u_z")
    }

    _login(c, b06_env["u_r"])
    regs = c.get(
        "/api/v1/lookups/scopes",
        params={"kind": "region", "for_action": "POST /branches"},
    )
    assert regs.status_code == 200
    assert [i["id"] for i in regs.json()["items"]] == [str(b06_env["reg1"])]

    # People lookup: out-of-scope branch_id -> 403, in-scope -> active E employees
    assert (
        c.get(
            "/api/v1/lookups/people",
            params={"for_action": "PATCH /branches/{id}", "branch_id": b06_env["oid_2"]},
        ).status_code
        == 403
    )
    ppl = c.get(
        "/api/v1/lookups/people",
        params={"for_action": "PATCH /branches/{id}", "branch_id": b06_env["oid_1"]},
    )
    assert ppl.status_code == 200
    assert [i["id"] for i in ppl.json()["items"]] == [b06_env["u_e1"]]


def test_b06_demo_registry_context_switch(monkeypatch) -> None:
    if not os.environ.get("DEMO_DATABASE_URL"):
        pytest.fail("DEMO_DATABASE_URL is required for B06 demo HTTP integration")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("CSRF_HMAC_KEY", "synthetic-b06-csrf-key-0123456789")

    with TestClient(create_app()) as client:
        admin = client.post("/api/v1/demo/session", json={"persona_id": "demo_a"})
        assert admin.status_code == 200, admin.text
        assert admin.json()["capabilities"] == ["session.read", "GET /directories"]
        assert "dirs" in admin.json()["menu_keys"]
        assert "branches" not in admin.json()["menu_keys"]
        assert "GET /readings" not in admin.json()["capabilities"]
        assert "POST /equipment" not in admin.json()["capabilities"]

        login = client.post("/api/v1/demo/session", json={"persona_id": "demo_e"})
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
        before = client.get("/api/v1/branches")
        assert before.status_code == 200
        assert [branch["id"] for branch in before.json()["items"]] == ["1201"]
        assert before.json()["items"][0]["allowed_actions"] == ["POST /readings"]

        card = client.get("/api/v1/branches/1201")
        assert card.status_code == 200
        assert card.headers["etag"] == '"1"'
        assert card.json()["passport"]["branch_id"] == "1201"
        assert card.json()["allowed_actions"] == ["POST /readings"]

        changed = client.put(
            "/api/v1/session/context",
            json={"context_id": "a:a_demo_e_zone"},
            headers={"X-CSRF-Token": session["csrf_token"]},
        )
        assert changed.status_code == 200, changed.text
        # A Z context keeps its own menu and never receives the manual input action.
        assert changed.json()["menu_keys"] == [
            "my_day",
            "zone",
            "branches",
            "meters",
            "resources",
        ]
        assert changed.json()["capabilities"] == [
            "session.read",
            "GET /branches",
            "GET /equipment",
            "GET /readings",
            "POST /equipment",
        ]
        zone_card = client.get("/api/v1/branches/1201")
        assert zone_card.status_code == 200
        assert zone_card.json()["allowed_actions"] == []
        after = client.get("/api/v1/branches")
        assert after.status_code == 200
        assert [branch["id"] for branch in after.json()["items"]] == ["1201", "1202"]

        # Switching back to the E context restores the resources screen metadata.
        back = client.put(
            "/api/v1/session/context",
            json={"context_id": "a:a_demo_e"},
            headers={"X-CSRF-Token": session["csrf_token"]},
        )
        assert back.status_code == 200, back.text
        assert back.json()["menu_keys"] == [
            "my_day",
            "branch",
            "branches",
            "meters",
            "resources",
        ]
        assert back.json()["capabilities"] == [
            "session.read",
            "GET /branches",
            "GET /equipment",
            "GET /readings",
            "POST /readings",
        ]
        assert client.get("/api/v1/branches/1201").json()["allowed_actions"] == ["POST /readings"]

        # M keeps the existing registry menu and does not receive manual input.
        manager = client.post("/api/v1/demo/session", json={"persona_id": "demo_m"})
        assert manager.status_code == 200, manager.text
        assert manager.json()["menu_keys"] == [
            "my_day",
            "organization",
            "branches",
            "meters",
            "resources",
        ]
        assert manager.json()["capabilities"] == [
            "session.read",
            "GET /branches",
            "GET /equipment",
            "GET /readings",
        ]
        manager_card = client.get("/api/v1/branches/1201")
        assert manager_card.status_code == 200
        assert manager_card.json()["allowed_actions"] == ["PATCH /branches/{id}"]


def test_g2r1_branch_reading_action_by_role_and_status(b06_env) -> None:
    c: TestClient = b06_env["client"]
    admin = b06_env["admin"]
    o1, o2 = b06_env["oid_1"], b06_env["oid_2"]

    # An active branch in the employee scope exposes the manual input command.
    _login(c, b06_env["u_e1"])
    card = c.get(f"/api/v1/branches/{o1}")
    assert card.status_code == 200, card.text
    assert card.json()["allowed_actions"] == ["POST /readings"]
    listing = c.get("/api/v1/branches")
    assert next(row for row in listing.json()["items"] if row["id"] == o1)["allowed_actions"] == [
        "POST /readings"
    ]

    # A branch outside the employee scope stays indistinguishable from a missing one.
    foreign = c.get(f"/api/v1/branches/{o2}")
    assert foreign.status_code == 404
    assert foreign.json()["error"]["code"] == "NOT_FOUND"
    missing = c.get(f"/api/v1/branches/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NOT_FOUND"

    # Registry managers keep the registry action and never receive manual input.
    _login(c, b06_env["u_m"])
    manager = c.get(f"/api/v1/branches/{o1}")
    assert manager.status_code == 200
    assert manager.json()["allowed_actions"] == ["PATCH /branches/{id}"]
    _login(c, b06_env["u_r"])
    regional = c.get(f"/api/v1/branches/{o1}")
    assert "POST /readings" not in regional.json()["allowed_actions"]
    assert "POST /branches/{id}/close" in regional.json()["allowed_actions"]
    _login(c, b06_env["u_z"])
    technician = c.get(f"/api/v1/branches/{o1}")
    assert technician.status_code == 200
    assert technician.json()["allowed_actions"] == []
    _login(c, b06_env["u_a"])
    assert c.get(f"/api/v1/branches/{o1}").status_code == 404

    # Closed and merged branches hide the manual input command for E.
    with admin.begin() as db:
        db.execute(
            text(
                "UPDATE offices SET status = 'closed', version = version + 1 WHERE office_id = :id"
            ),
            {"id": o1},
        )
    _login(c, b06_env["u_e1"])
    closed = c.get(f"/api/v1/branches/{o1}")
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"
    assert closed.json()["allowed_actions"] == []
    assert (
        next(row for row in c.get("/api/v1/branches").json()["items"] if row["id"] == o1)[
            "allowed_actions"
        ]
        == []
    )

    with admin.begin() as db:
        db.execute(
            text("""
                UPDATE offices SET status = 'merged', merged_into_id = :target,
                  version = version + 1
                WHERE office_id = :id
            """),
            {"target": o2, "id": o1},
        )
    merged = c.get(f"/api/v1/branches/{o1}")
    assert merged.status_code == 200
    assert merged.json()["status"] == "merged"
    assert merged.json()["allowed_actions"] == []
    assert (
        next(row for row in c.get("/api/v1/branches").json()["items"] if row["id"] == o1)[
            "allowed_actions"
        ]
        == []
    )


def test_g2demo_session_capabilities_roles_and_context_switch(b06_env) -> None:
    c: TestClient = b06_env["client"]
    suffix = b06_env["suffix"]
    o1, o3 = b06_env["oid_1"], b06_env["oid_3"]

    def session_for(uid: str) -> dict:
        _login(c, uid)
        response = c.get("/api/v1/session")
        assert response.status_code == 200
        return response.json()

    expectations = (
        (b06_env["u_e1"], True, False),
        (b06_env["u_m"], False, False),
        (b06_env["u_z"], False, True),
        (b06_env["u_r"], False, False),
        (b06_env["u_r_net"], False, False),
    )
    for uid, manual_input, equipment_create in expectations:
        session = session_for(uid)
        assert {"meters", "resources", "branches"} <= set(session["menu_keys"])
        assert {"GET /branches", "GET /equipment", "GET /readings"} <= set(session["capabilities"])
        assert ("POST /readings" in session["capabilities"]) is manual_input
        assert ("POST /equipment" in session["capabilities"]) is equipment_create
        assert "GET /directories" not in session["capabilities"]

    administrator = session_for(b06_env["u_a"])
    assert "dirs" in administrator["menu_keys"]
    assert administrator["capabilities"] == ["session.read", "GET /directories"]
    assert "GET /readings" not in administrator["capabilities"]
    assert "POST /equipment" not in administrator["capabilities"]
    assert c.get("/api/v1/directories").status_code == 200
    assert c.get("/api/v1/directories/resource/entries").status_code == 200
    denied = c.post(
        "/api/v1/equipment",
        json={
            "branch_id": o1,
            "kind_id": "meter",
            "serial": "A-NOT-ALLOWED",
            "valid_from": "2026-11-26",
            "next_service_date": "2027-11-26",
            "reason": "administrator must not create equipment",
        },
        headers={"X-CSRF-Token": administrator["csrf_token"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert denied.status_code == 403

    # E -> Z -> E keeps the canonical capabilities of the active context and scope.
    csrf = _login(c, b06_env["u_e1"])
    employee = c.get("/api/v1/session").json()
    assert "POST /readings" in employee["capabilities"]
    zone = c.put(
        "/api/v1/session/context",
        json={"context_id": f"a:asg_e1z_{suffix}"},
        headers={"X-CSRF-Token": csrf},
    )
    assert zone.status_code == 200, zone.text
    assert set(zone.json()["menu_keys"]) == {
        "my_day",
        "zone",
        "branches",
        "meters",
        "resources",
    }
    assert "POST /equipment" in zone.json()["capabilities"]
    assert "POST /readings" not in zone.json()["capabilities"]
    assert {item["id"] for item in c.get("/api/v1/branches").json()["items"]} == {o1, o3}
    back = c.put(
        "/api/v1/session/context",
        json={"context_id": f"a:asg_e1_{suffix}"},
        headers={"X-CSRF-Token": zone.json()["csrf_token"]},
    )
    assert back.status_code == 200, back.text
    assert "POST /readings" in back.json()["capabilities"]
    assert "POST /equipment" not in back.json()["capabilities"]
    assert {item["id"] for item in c.get("/api/v1/branches").json()["items"]} == {o1}
