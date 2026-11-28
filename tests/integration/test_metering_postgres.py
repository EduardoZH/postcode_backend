"""PostgreSQL 16 integration tests for B09: channels, periods, tariffs, views and B07 links."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import uuid
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from app.db import limited_runtime_role
from app.main import create_app
from app.metering import (
    active_tariff,
    get_or_create_period,
    lock_resource_for_reference,
    readings_history,
    tariff_versions_through,
)

PASSWORD = "SecretPass123!"
CSRF_KEY = "synthetic-b09-csrf-key-0123456789"


@pytest.fixture
def b09_env(monkeypatch):
    monkeypatch.setenv("CSRF_HMAC_KEY", CSRF_KEY)
    app_url = os.environ.get("DATABASE_URL")
    admin_url = os.environ.get("MIGRATION_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.fail("DATABASE_URL and MIGRATION_DATABASE_URL are required")
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    app_engine = create_engine(app_url, pool_pre_ping=True)
    suffix = secrets.token_hex(4)

    reg1 = 6000 + int(suffix[:3], 16) % 700
    reg2 = reg1 + 1
    city = f"city_{suffix}"
    org_id = f"org_{suffix}"
    zone_id = f"zone_{suffix}"
    o1, o2, o3, o_closed = (f"o{i}_{suffix}" for i in (1, 2, 3, 4))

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
                "VALUES (:r1,'R1','C1'),(:r2,'R2','C2')"
            ),
            {"r1": reg1, "r2": reg2},
        )
        conn.execute(
            text(
                "INSERT INTO climate_cities(city_id, city_name, region_code, valid_from) "
                "VALUES (:city,'City 1',:r1,'2020-01-01')"
            ),
            {"city": city, "r1": reg1},
        )
        conn.execute(
            text("INSERT INTO organizations(id, name) VALUES (:id, :name)"),
            {"id": org_id, "name": f"Org {suffix}"},
        )
        conn.execute(
            text("INSERT INTO service_zones(id, name) VALUES (:id, :name)"),
            {"id": zone_id, "name": f"Zone {suffix}"},
        )
        conn.execute(
            text("""
                INSERT INTO offices(office_id, code, name, address, region_code, city_id,
                  organization_id, zone_id, type_id, status)
                VALUES
                  (:o1, :c1, :c1, 'Addr 1', :r1, :city, :org, :zone, 'standard', 'active'),
                  (:o2, :c2, :c2, 'Addr 2', :r2, NULL, NULL, NULL, 'standard', 'active'),
                  (:o3, :c3, :c3, 'Addr 3', :r1, NULL, NULL, :zone, 'standard', 'active'),
                  (:oc, :cc, :cc, 'Addr 4', :r1, NULL, :org, :zone, 'standard', 'closed')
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
                "city": city,
                "org": org_id,
                "zone": zone_id,
            },
        )
        for office_id, passport_id in ((o1, f"pv1_{suffix}"), (o3, f"pv3_{suffix}")):
            conn.execute(
                text("""
                    INSERT INTO passport_versions(id, office_id, valid_from, area_m2, floors,
                      ceiling_h, status)
                    VALUES (:pid, :oid, DATE '2022-01-01', 100, 1, 3, 'approved')
                """),
                {"pid": passport_id, "oid": office_id},
            )
        for kind, scope_id, label in (
            ("region", str(reg1), f"Reg1 {suffix}"),
            ("region", str(reg2), f"Reg2 {suffix}"),
            ("organization", org_id, f"Org {suffix}"),
            ("zone", zone_id, f"Zone {suffix}"),
            ("branch", o1, f"C1-{suffix}"),
            ("branch", o2, f"C2-{suffix}"),
            ("branch", o3, f"C3-{suffix}"),
            ("branch", o_closed, f"CC-{suffix}"),
            ("network", "net", "Network"),
        ):
            conn.execute(
                text(
                    "INSERT INTO access_scopes(kind, id, label) VALUES (:k,:i,:l) "
                    "ON CONFLICT (kind, id) DO NOTHING"
                ),
                {"k": kind, "i": scope_id, "l": label},
            )
        for uid in users:
            conn.execute(
                text(
                    "INSERT INTO users(id, full_name, work_email, normalized_email, "
                    "password_hash, status) VALUES (:id,:name,:mail,:mail,:pw,'active')"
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
                    "VALUES (:aid,:uid,:role,:kind,:scope,'active')"
                ),
                {"aid": aid, "uid": uid, "role": role, "kind": kind, "scope": scope_id},
            )

    environment = {
        "admin": admin_engine,
        "app_engine": app_engine,
        "suffix": suffix,
        "reg1": reg1,
        "reg2": reg2,
        "city": city,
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
        "offices": (o1, o2, o3, o_closed),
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
            for table in (
                "mv_results",
                "energy_indicators",
                "baselines",
                "reading_periods",
                "tariffs",
                "weather",
            ):
                if table == "tariffs":
                    conn.execute(
                        text("DELETE FROM tariffs WHERE region_code IN (:r1,:r2)"),
                        {"r1": reg1, "r2": reg2},
                    )
                elif table == "weather":
                    conn.execute(text("DELETE FROM weather WHERE city_id = :city"), {"city": city})
                elif table == "reading_periods":
                    conn.execute(
                        text("""
                            DELETE FROM reading_periods WHERE office_id IN
                              (SELECT office_id FROM offices WHERE region_code IN (:r1,:r2))
                        """),
                        {"r1": reg1, "r2": reg2},
                    )
                else:
                    conn.execute(
                        text(f"""
                            DELETE FROM {table} WHERE office_id IN
                              (SELECT office_id FROM offices WHERE region_code IN (:r1,:r2))
                        """),
                        {"r1": reg1, "r2": reg2},
                    )
            conn.execute(
                text("""
                    DELETE FROM readings WHERE meter_id IN (
                      SELECT m.meter_id FROM meters m JOIN offices o ON o.office_id = m.office_id
                      WHERE o.region_code IN (:r1,:r2))
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("""
                    DELETE FROM meters WHERE office_id IN
                      (SELECT office_id FROM offices WHERE region_code IN (:r1,:r2))
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("""
                    DELETE FROM equipment WHERE office_id IN
                      (SELECT office_id FROM offices WHERE region_code IN (:r1,:r2))
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("DELETE FROM custom_field_definitions WHERE name LIKE :pattern"),
                {"pattern": f"%{suffix}%"},
            )
            conn.execute(
                text("DELETE FROM dictionary_items WHERE name LIKE :pattern"),
                {"pattern": f"%{suffix}%"},
            )
            conn.execute(
                text("""
                    DELETE FROM office_responsibles WHERE office_id IN
                      (SELECT office_id FROM offices WHERE region_code IN (:r1,:r2))
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("""
                    DELETE FROM passport_versions WHERE office_id IN
                      (SELECT office_id FROM offices WHERE region_code IN (:r1,:r2))
                """),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("DELETE FROM offices WHERE region_code IN (:r1,:r2)"),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(
                text("DELETE FROM assignments WHERE user_id = ANY(:uids)"), {"uids": users}
            )
            conn.execute(text("DELETE FROM users WHERE id = ANY(:uids)"), {"uids": users})
            conn.execute(
                text("""
                    DELETE FROM access_scopes WHERE id IN
                      (:o1,:o2,:o3,:oc,:org,:zone,:r1,:r2)
                """),
                {
                    "o1": o1,
                    "o2": o2,
                    "o3": o3,
                    "oc": o_closed,
                    "org": org_id,
                    "zone": zone_id,
                    "r1": str(reg1),
                    "r2": str(reg2),
                },
            )
            conn.execute(text("DELETE FROM climate_cities WHERE city_id = :city"), {"city": city})
            conn.execute(
                text("DELETE FROM regions WHERE region_code IN (:r1,:r2)"),
                {"r1": reg1, "r2": reg2},
            )
            conn.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": org_id})
            conn.execute(text("DELETE FROM service_zones WHERE id = :id"), {"id": zone_id})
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


def _add_resource(
    admin_engine, suffix: str, *, tag: str, unit: str, bands: tuple[str, ...] = ("default",)
) -> str:
    resource_id = f"res_{tag}_{suffix}"
    with admin_engine.begin() as db:
        db.execute(
            text("""
                INSERT INTO dictionary_items(id, dictionary, code, name, unit, tariff_bands)
                VALUES (:id, 'resource', :code, :name, :unit, CAST(:bands AS jsonb))
            """),
            {
                "id": resource_id,
                "code": f"code-{tag}-{suffix}",
                "name": f"Resource {tag} {suffix}",
                "unit": unit,
                "bands": json.dumps(list(bands)),
            },
        )
    return resource_id


def _add_meter(
    admin_engine,
    *,
    office_id: str,
    meter_id: str,
    resource: str,
    unit: str,
    initial: str = "0",
    valid_from: str = "2020-01-01",
    valid_to: str | None = None,
    serial: str = "12345678",
    band: str = "default",
) -> None:
    with admin_engine.begin() as db:
        db.execute(
            text("""
                INSERT INTO equipment(id, office_id, kind, serial, valid_from, valid_to)
                VALUES (:id, :office, 'meter', :serial, :vf, :vt)
            """),
            {
                "id": meter_id,
                "office": office_id,
                "serial": serial,
                "vf": date.fromisoformat(valid_from),
                "vt": date.fromisoformat(valid_to) if valid_to else None,
            },
        )
        db.execute(
            text("""
                INSERT INTO meters(meter_id, office_id, resource, unit, serial, installed_at,
                  initial_value, tariff_band)
                VALUES (:id, :office, :resource, :unit, :serial, :installed, :initial, :band)
            """),
            {
                "id": meter_id,
                "office": office_id,
                "resource": resource,
                "unit": unit,
                "serial": serial,
                "installed": date.fromisoformat(valid_from),
                "initial": Decimal(initial),
                "band": band,
            },
        )


def _add_reading(
    admin_engine,
    *,
    meter_id: str,
    reading_id: str,
    reading_date: str,
    value: str,
    revision_no: int = 1,
    status: str = "active",
    supersedes: str | None = None,
    source: str = "synthetic",
    baseline: bool = False,
    final: bool = False,
    author: str | None = None,
    photo: str | None = None,
) -> str:
    reading_pk = f"{reading_id}:r{revision_no}:{uuid.uuid4().hex[:8]}"
    with admin_engine.begin() as db:
        db.execute(
            text("""
                INSERT INTO readings(id, reading_id, revision_no, supersedes_id, meter_id,
                  reading_date, value, source, status, author_id, photo_id,
                  is_baseline, is_final)
                VALUES (:id, :reading_id, :revision, :supersedes, :meter, :reading_date,
                  :value, :source, :status, :author, :photo, :baseline, :final)
            """),
            {
                "id": reading_pk,
                "reading_id": reading_id,
                "revision": revision_no,
                "supersedes": supersedes,
                "meter": meter_id,
                "reading_date": date.fromisoformat(reading_date),
                "value": Decimal(value),
                "source": source,
                "status": status,
                "author": author,
                "photo": photo,
                "baseline": baseline,
                "final": final,
            },
        )
    return reading_pk


def _add_tariff(
    admin_engine,
    *,
    tariff_id: str,
    region_code: int,
    resource: str,
    price: str,
    valid_from: str,
    unit: str = "kWh",
    band: str = "default",
    reason: str = "test",
) -> None:
    with admin_engine.begin() as db:
        db.execute(
            text("""
                INSERT INTO tariffs(id, region_code, resource, price, unit, valid_from, reason,
                  tariff_band)
                VALUES (:id, :region, :resource, :price, :unit, :valid_from, :reason, :band)
            """),
            {
                "id": tariff_id,
                "region": region_code,
                "resource": resource,
                "price": Decimal(price),
                "unit": unit,
                "valid_from": date.fromisoformat(valid_from),
                "reason": reason,
                "band": band,
            },
        )


def _add_weather(
    admin_engine, *, city: str, days: tuple[str, ...], t_mean: str | Decimal = "-5.0"
) -> None:
    with admin_engine.begin() as db:
        for day in days:
            db.execute(
                text("INSERT INTO weather(city_id, date, t_mean) VALUES (:city, :day, :t)"),
                {"city": city, "day": date.fromisoformat(day), "t": Decimal(str(t_mean))},
            )


def _month_days(year: int, month: int) -> tuple[str, ...]:
    """Every calendar day of a month, used for complete daily weather series."""
    return tuple(
        f"{year:04d}-{month:02d}-{day:02d}" for day in range(1, monthrange(year, month)[1] + 1)
    )


def _expect_integrity_error(admin_engine, statement: str, params: dict) -> None:
    """Run a statement in a savepoint and require a database constraint violation."""
    with admin_engine.begin() as db, pytest.raises(IntegrityError), db.begin_nested():
        db.execute(text(statement), params)


def _intervals(admin_engine, *, office: str, month: str) -> list[dict]:
    with admin_engine.connect() as db:
        return [
            dict(row)
            for row in db.execute(
                text("""
                    SELECT * FROM v_consumption_intervals
                    WHERE office_id = :office AND month = :month
                    ORDER BY meter_id, reading_date
                """),
                {"office": office, "month": date.fromisoformat(month)},
            ).mappings()
        ]


def _monthly(admin_engine, *, office: str, month: str) -> dict[str, dict]:
    with admin_engine.connect() as db:
        return {
            row["resource"]: dict(row)
            for row in db.execute(
                text("""
                    SELECT * FROM v_monthly_consumption
                    WHERE office_id = :office AND month = :month
                """),
                {"office": office, "month": date.fromisoformat(month)},
            ).mappings()
        }


# ---------------------------------------------------------------------------
# Criterion 1 — equipment, channels and reading history
# ---------------------------------------------------------------------------


def test_b09_schema_channels_history_and_constraints(b09_env) -> None:
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]
    resource = _add_resource(admin, suf, tag="elec", unit="kWh")
    meter = f"meter_{suf}"
    _add_meter(admin, office_id=o1, meter_id=meter, resource=resource, unit="kWh", initial="10")

    first = _add_reading(
        admin,
        meter_id=meter,
        reading_id=f"log_{suf}",
        reading_date="2023-01-01",
        value="100.00",
        author=None,
        photo=None,
    )
    with admin.connect() as db:
        history = readings_history(db, meter_id=meter)
    assert len(history) == 1
    assert history[0]["id"] == first
    assert history[0]["reading_id"] == f"log_{suf}"
    assert history[0]["revision_no"] == 1
    assert history[0]["status"] == "active"
    assert history[0]["custom"] == {}

    # A second active revision of the same logical reading is rejected.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO readings(id, reading_id, revision_no, meter_id, reading_date,
              value, source)
            VALUES (:id, :logical, 2, :meter, DATE '2023-01-02', 101, 'manual')
        """,
        {"id": f"dup-{suf}", "logical": f"log_{suf}", "meter": meter},
    )
    # The same source date can have only one active revision.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO readings(id, reading_id, revision_no, meter_id, reading_date,
              value, source)
            VALUES (:id, :logical, 1, :meter, DATE '2023-01-01', 99, 'manual')
        """,
        {"id": f"dup2-{suf}", "logical": f"other_{suf}", "meter": meter},
    )
    # Baseline and final cannot be combined, and a meter has one of each.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO readings(id, reading_id, revision_no, meter_id, reading_date,
              value, source, is_baseline, is_final)
            VALUES (:id, :logical, 1, :meter, DATE '2023-02-01', 5, 'manual', true, true)
        """,
        {"id": f"bf-{suf}", "logical": f"bf_{suf}", "meter": meter},
    )
    _add_reading(
        admin,
        meter_id=meter,
        reading_id=f"base_{suf}",
        reading_date="2023-02-01",
        value="105",
        baseline=True,
    )
    _expect_integrity_error(
        admin,
        """
            INSERT INTO readings(id, reading_id, revision_no, meter_id, reading_date,
              value, source, is_baseline)
            VALUES (:id, :logical, 1, :meter, DATE '2023-02-02', 6, 'manual', true)
        """,
        {"id": f"b2-{suf}", "logical": f"b2_{suf}", "meter": meter},
    )
    # A channel must point at an existing equipment card in the same office.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO meters(meter_id, office_id, resource, unit, serial, installed_at,
              initial_value)
            VALUES (:id, :office, :resource, 'kWh', '1', DATE '2020-01-01', 0)
        """,
        {"id": f"ghost_{suf}", "office": o1, "resource": resource},
    )
    _expect_integrity_error(
        admin,
        """
            INSERT INTO meters(meter_id, office_id, resource, unit, serial, installed_at,
              initial_value)
            VALUES (:id, :other, :resource, 'kWh', '1', DATE '2020-01-01', 0)
        """,
        {"id": meter, "other": b09_env["o3"], "resource": resource},
    )

    # Corrections add a revision with a new stable reading id and keep history.
    with admin.begin() as db:
        db.execute(text("UPDATE readings SET status = 'superseded' WHERE id = :id"), {"id": first})
    corrected = _add_reading(
        admin,
        meter_id=meter,
        reading_id=f"log_{suf}",
        reading_date="2023-01-01",
        value="100.50",
        revision_no=2,
        supersedes=first,
        source="manual",
    )
    with admin.connect() as db:
        history = readings_history(db, meter_id=meter)
    assert [row["id"] for row in history if row["reading_id"] == f"log_{suf}"] == [
        first,
        corrected,
    ]
    assert any(row["supersedes_id"] == first for row in history)
    # The custom JSONB stores an object for equipment and readings.
    with admin.begin() as db:
        db.execute(
            text('UPDATE readings SET custom = \'{"note": "checked"}\'::jsonb WHERE id = :id'),
            {"id": corrected},
        )
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT custom ->> 'note' FROM readings WHERE id = :id"), {"id": corrected}
            )
            == "checked"
        )
        assert db.scalar(text("SELECT custom FROM equipment WHERE id = :id"), {"id": meter}) == {}


# ---------------------------------------------------------------------------
# Criterion 2 — tariff versions on a date
# ---------------------------------------------------------------------------


def test_b09_tariff_versions_and_reference_lock(b09_env) -> None:
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    reg1 = b09_env["reg1"]
    resource = _add_resource(admin, suf, tag="elec", unit="kWh", bands=("default", "day"))
    _add_tariff(
        admin,
        tariff_id=f"t1_{suf}",
        region_code=reg1,
        resource=resource,
        price="10.00",
        valid_from="2023-01-01",
    )
    _add_tariff(
        admin,
        tariff_id=f"t2_{suf}",
        region_code=reg1,
        resource=resource,
        price="20.00",
        valid_from="2023-03-01",
    )
    # A backdated version inserted later closes the preceding interval.
    _add_tariff(
        admin,
        tariff_id=f"t3_{suf}",
        region_code=reg1,
        resource=resource,
        price="15.00",
        valid_from="2023-02-01",
    )
    _add_tariff(
        admin,
        tariff_id=f"t4_{suf}",
        region_code=reg1,
        resource=resource,
        price="30.00",
        valid_from="2023-01-01",
        band="day",
    )
    with admin.connect() as db:
        assert (
            active_tariff(db, region_code=reg1, resource=resource, on_date=date(2022, 12, 31))
            is None
        )
        january = active_tariff(db, region_code=reg1, resource=resource, on_date=date(2023, 1, 1))
        assert january["id"] == f"t1_{suf}"
        assert january["valid_to_exclusive"] == date(2023, 2, 1)
        assert (
            active_tariff(db, region_code=reg1, resource=resource, on_date=date(2023, 1, 31))["id"]
            == f"t1_{suf}"
        )
        assert (
            active_tariff(db, region_code=reg1, resource=resource, on_date=date(2023, 2, 1))["id"]
            == f"t3_{suf}"
        )
        backdated = active_tariff(
            db, region_code=reg1, resource=resource, on_date=date(2023, 2, 28)
        )
        assert backdated["id"] == f"t3_{suf}"
        assert backdated["valid_to_exclusive"] == date(2023, 3, 1)
        assert backdated["price"] == Decimal("15.00")
        assert (
            active_tariff(db, region_code=reg1, resource=resource, on_date=date(2023, 3, 1))["id"]
            == f"t2_{suf}"
        )
        assert (
            active_tariff(
                db, region_code=reg1, resource=resource, on_date=date(2023, 2, 1), tariff_band="day"
            )["id"]
            == f"t4_{suf}"
        )
        assert (
            active_tariff(
                db, region_code=reg1, resource=resource, on_date=date(2023, 9, 1), tariff_band="day"
            )["unit"]
            == "kWh"
        )
        # No tariff in another region.
        assert (
            active_tariff(
                db, region_code=b09_env["reg2"], resource=resource, on_date=date(2023, 2, 1)
            )
            is None
        )
        history = tariff_versions_through(
            db, region_code=reg1, resource=resource, through=date(2023, 2, 28)
        )
        assert [row["id"] for row in history] == [f"t1_{suf}", f"t3_{suf}"]
        assert history[0]["valid_to_exclusive"] == date(2023, 2, 1)
        assert history[1]["valid_to_exclusive"] == date(2023, 3, 1)

    # The natural key includes region, resource, band and start.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO tariffs(id, region_code, resource, price, unit, valid_from, reason)
            VALUES (:id, :region, :resource, 1, 'kWh', DATE '2023-02-01', 'duplicate')
        """,
        {"id": f"dup_{suf}", "region": reg1, "resource": resource},
    )
    _expect_integrity_error(
        admin,
        """
            INSERT INTO tariffs(id, region_code, resource, price, unit, valid_from)
            VALUES (:id, :region, :resource, -1, 'kWh', DATE '2024-01-01')
        """,
        {"id": f"neg_{suf}", "region": reg1, "resource": resource},
    )

    # New references serialize with catalogue unit/band changes under the shared lock.
    with admin.begin() as db:
        locked = lock_resource_for_reference(
            db, resource=resource, unit="kWh", tariff_band="default"
        )
        assert locked["code"] == f"code-elec-{suf}"
        with pytest.raises(HTTPException) as wrong_unit:
            lock_resource_for_reference(db, resource=resource, unit="m3", tariff_band="default")
        assert wrong_unit.value.status_code == 422
        with pytest.raises(HTTPException) as unknown_band:
            lock_resource_for_reference(db, resource=resource, unit="kWh", tariff_band="night")
        assert unknown_band.value.status_code == 422


# ---------------------------------------------------------------------------
# Criterion 3 — empty periods
# ---------------------------------------------------------------------------


def test_b09_periods_stable_and_concurrent(b09_env) -> None:
    admin = b09_env["admin"]
    app_engine = b09_env["app_engine"]
    o1, o2 = b09_env["o1"], b09_env["o2"]

    with Session(app_engine) as db, db.begin():
        first = get_or_create_period(db, office_id=o1, month=date(2023, 1, 15))
        again = get_or_create_period(db, office_id=o1, month=date(2023, 1, 1))
        february = get_or_create_period(db, office_id=o1, month=date(2023, 2, 1))
        other_office = get_or_create_period(db, office_id=o2, month=date(2023, 1, 1))
    assert first == again
    assert first["month"] == date(2023, 1, 1)
    assert first["status"] == "open"
    assert first["version"] == 1
    assert first["closed_at"] is None
    assert first["closed_by"] is None
    assert february["id"] != first["id"]
    assert other_office["id"] != first["id"]

    # A closed period keeps its version and status on later reads.
    with admin.begin() as db:
        db.execute(
            text("""
                UPDATE reading_periods SET status = 'closed', version = version + 1,
                  closed_at = now(), closed_by = :by WHERE id = :id
            """),
            {"id": first["id"], "by": b09_env["u_a"]},
        )
    with Session(app_engine) as db, db.begin():
        closed = get_or_create_period(db, office_id=o1, month=date(2023, 1, 1))
    assert closed["status"] == "closed"
    assert closed["version"] == 2
    assert closed["id"] == first["id"]
    assert closed["closed_at"] is not None
    assert closed["closed_by"] == b09_env["u_a"]

    # Concurrent lazy creations under the restricted runtime role stay a single row.
    office = b09_env["o3"]
    barrier = threading.Barrier(4)

    def open_period():
        with Session(app_engine) as db, db.begin():
            barrier.wait(timeout=10)
            return get_or_create_period(db, office_id=office, month=date(2024, 5, 1))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [
            future.result(timeout=30) for future in [pool.submit(open_period) for _ in range(4)]
        ]
    assert {row["id"] for row in results} == {results[0]["id"]}
    assert all(row["status"] == "open" and row["version"] == 1 for row in results)
    with admin.connect() as db:
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM reading_periods "
                    "WHERE office_id = :office AND month = DATE '2024-05-01'"
                ),
                {"office": office},
            )
            == 1
        )

    # Concurrent reads under the runtime role return the same stable period row.
    read_barrier = threading.Barrier(4)

    def read_period():
        with Session(app_engine) as db, db.begin():
            read_barrier.wait(timeout=10)
            return get_or_create_period(db, office_id=office, month=date(2024, 5, 1))

    with ThreadPoolExecutor(max_workers=4) as pool:
        reads = [
            future.result(timeout=30) for future in [pool.submit(read_period) for _ in range(4)]
        ]
    assert {row["id"] for row in reads} == {results[0]["id"]}

    # The database enforces the first-day month key.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO reading_periods(id, office_id, month)
            VALUES (:id, :office, DATE '2024-06-15')
        """,
        {"id": f"bad_{b09_env['suffix']}", "office": o1},
    )


# ---------------------------------------------------------------------------
# Criterion 5 — consumption views
# ---------------------------------------------------------------------------


def test_b09_consumption_views(b09_env) -> None:
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1, o2 = b09_env["o1"], b09_env["o2"]
    reg1 = b09_env["reg1"]
    city = b09_env["city"]

    electricity = _add_resource(admin, suf, tag="elec", unit="kWh")
    water = _add_resource(admin, suf, tag="water", unit="m3")
    cheap = _add_resource(admin, suf, tag="cheap", unit="kWh")
    _add_tariff(
        admin,
        tariff_id=f"t1_{suf}",
        region_code=reg1,
        resource=electricity,
        price="42.50",
        valid_from="2023-01-01",
        reason="CSV",
    )
    _add_tariff(
        admin,
        tariff_id=f"t2_{suf}",
        region_code=reg1,
        resource=electricity,
        price="50.00",
        valid_from="2023-02-01",
        reason="February",
    )
    _add_tariff(
        admin,
        tariff_id=f"t3_{suf}",
        region_code=reg1,
        resource=cheap,
        price="0.50",
        valid_from="2023-01-01",
        reason="Rounding",
    )

    m1, m2, m3, m4, m_old, m_new, m_reg2 = (f"m{i}_{suf}" for i in range(1, 8))
    _add_meter(admin, office_id=o1, meter_id=m1, resource=electricity, unit="kWh", initial="0")
    _add_meter(admin, office_id=o1, meter_id=m2, resource=electricity, unit="kWh", initial="0")
    _add_meter(admin, office_id=o1, meter_id=m3, resource=water, unit="m3", initial="0")
    _add_meter(admin, office_id=o1, meter_id=m4, resource=cheap, unit="kWh", initial="0")
    _add_meter(admin, office_id=o1, meter_id=m_old, resource=electricity, unit="kWh", initial="0")
    _add_meter(admin, office_id=o1, meter_id=m_new, resource=electricity, unit="kWh", initial="0")
    _add_meter(admin, office_id=o2, meter_id=m_reg2, resource=electricity, unit="kWh", initial="0")

    _add_reading(
        admin, meter_id=m1, reading_id=f"m1a_{suf}", reading_date="2023-01-01", value="100.00"
    )
    first_revision = _add_reading(
        admin, meter_id=m1, reading_id=f"m1b_{suf}", reading_date="2023-01-31", value="101.00"
    )
    _add_reading(
        admin, meter_id=m2, reading_id=f"m2a_{suf}", reading_date="2022-12-31", value="556"
    )
    _add_reading(
        admin, meter_id=m2, reading_id=f"m2b_{suf}", reading_date="2023-01-31", value="1921"
    )
    _add_reading(
        admin, meter_id=m3, reading_id=f"m3a_{suf}", reading_date="2023-01-31", value="5.00"
    )
    for index, (day, value) in enumerate(
        (("2023-01-10", "0.01"), ("2023-01-20", "0.02"), ("2023-01-31", "0.03"))
    ):
        _add_reading(
            admin, meter_id=m4, reading_id=f"m4{index}_{suf}", reading_date=day, value=value
        )
    _add_reading(
        admin, meter_id=m_reg2, reading_id=f"mr1_{suf}", reading_date="2023-01-31", value="10"
    )
    _add_reading(
        admin, meter_id=m_reg2, reading_id=f"mr2_{suf}", reading_date="2023-02-28", value="20"
    )

    # Replacement: the old series ends with an explicit final; the new series starts
    # from its baseline and its first interval contributes zero.
    _add_reading(
        admin, meter_id=m_old, reading_id=f"old1_{suf}", reading_date="2023-02-01", value="200"
    )
    _add_reading(
        admin,
        meter_id=m_old,
        reading_id=f"old2_{suf}",
        reading_date="2023-02-15",
        value="210",
        final=True,
    )
    _add_reading(
        admin,
        meter_id=m_new,
        reading_id=f"new1_{suf}",
        reading_date="2023-02-15",
        value="500",
        baseline=True,
    )
    _add_reading(
        admin, meter_id=m_new, reading_id=f"new2_{suf}", reading_date="2023-02-28", value="510"
    )
    with admin.begin() as db:
        db.execute(
            text("""
                UPDATE equipment SET previous_meter_id = :old, replacement_meter_id = NULL
                WHERE id = :new
            """),
            {"old": m_old, "new": m_new},
        )
        db.execute(
            text("UPDATE equipment SET replacement_meter_id = :new WHERE id = :old"),
            {"old": m_old, "new": m_new},
        )

    # A correction replaces the active revision without changing the source date.
    with admin.begin() as db:
        db.execute(
            text("UPDATE readings SET status = 'superseded' WHERE id = :id"),
            {"id": first_revision},
        )
    corrected = _add_reading(
        admin,
        meter_id=m1,
        reading_id=f"m1b_{suf}",
        reading_date="2023-01-31",
        value="102.00",
        revision_no=2,
        supersedes=first_revision,
        source="manual",
    )

    _add_weather(
        admin,
        city=city,
        days=_month_days(2023, 1) + _month_days(2023, 2),
    )

    def intervals(office: str, month: str) -> list[dict]:
        with admin.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    text("""
                        SELECT * FROM v_consumption_intervals
                        WHERE office_id = :office AND month = :month
                        ORDER BY meter_id, reading_date
                    """),
                    {"office": office, "month": date.fromisoformat(month)},
                ).mappings()
            ]

    def monthly(office: str, month: str) -> list[dict]:
        with admin.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    text("""
                        SELECT * FROM v_monthly_consumption
                        WHERE office_id = :office AND month = :month
                        ORDER BY resource
                    """),
                    {"office": office, "month": date.fromisoformat(month)},
                ).mappings()
            ]

    # Backdated tariff between two existing versions, effective from 2023-01-15.
    _add_tariff(
        admin,
        tariff_id=f"tback_{suf}",
        region_code=reg1,
        resource=electricity,
        price="45.00",
        valid_from="2023-01-15",
        reason="Backdated",
    )

    january = intervals(o1, "2023-01-01")
    by_key = {(row["meter_id"], row["reading_date"]): row for row in january}
    assert by_key[(m1, date(2023, 1, 1))]["consumption"] == Decimal("100.00")
    assert by_key[(m1, date(2023, 1, 1))]["cost_rub"] == Decimal("4250.00")
    # January 1 still uses the original version; January 31 uses the backdated one.
    assert by_key[(m1, date(2023, 1, 1))]["tariff_version_id"] == f"t1_{suf}"
    assert by_key[(m1, date(2023, 1, 31))]["tariff_version_id"] == f"tback_{suf}"
    # The active revision is the correction, and the previous value spans December.
    assert by_key[(m1, date(2023, 1, 31))]["reading_id"] == f"m1b_{suf}"
    assert by_key[(m1, date(2023, 1, 31))]["previous_value"] == Decimal("100.00")
    assert by_key[(m1, date(2023, 1, 31))]["consumption"] == Decimal("2.00")
    assert by_key[(m1, date(2023, 1, 31))]["cost_rub"] == Decimal("90.00")
    # Month filtering happens after LAG: 556 from December precedes 1921.
    assert by_key[(m2, date(2023, 1, 31))]["previous_value"] == Decimal("556")
    assert by_key[(m2, date(2023, 1, 31))]["consumption"] == Decimal("1365")
    assert by_key[(m2, date(2023, 1, 31))]["cost_rub"] == Decimal("61425.00")
    # Missing tariff keeps quantity and leaves the cost empty.
    assert by_key[(m3, date(2023, 1, 31))]["consumption"] == Decimal("5.00")
    assert by_key[(m3, date(2023, 1, 31))]["cost_rub"] is None
    assert by_key[(m3, date(2023, 1, 31))]["missing_tariff"] is True
    # Passport-on-date and city weather are joined per interval.
    assert by_key[(m1, date(2023, 1, 31))]["area_m2"] == Decimal("100")
    assert by_key[(m1, date(2023, 1, 31))]["t_mean"] == -5.0
    assert by_key[(m1, date(2023, 1, 31))]["city_id"] == city
    assert all(row["month"] == date(2023, 1, 1) for row in january)

    december = intervals(o1, "2022-12-01")
    december_m2 = next(row for row in december if row["meter_id"] == m2)
    assert december_m2["consumption"] == Decimal("556")
    assert december_m2["cost_rub"] is None
    assert december_m2["missing_tariff"] is True

    february = intervals(o1, "2023-02-01")
    feb = {(row["meter_id"], row["reading_date"]): row for row in february}
    assert feb[(m_old, date(2023, 2, 1))]["consumption"] == Decimal("200")
    assert feb[(m_old, date(2023, 2, 1))]["cost_rub"] == Decimal("10000.00")
    assert feb[(m_old, date(2023, 2, 15))]["is_final"] is True
    assert feb[(m_old, date(2023, 2, 15))]["consumption"] == Decimal("10")
    assert feb[(m_new, date(2023, 2, 15))]["is_baseline"] is True
    assert feb[(m_new, date(2023, 2, 15))]["consumption"] == Decimal("0")
    assert feb[(m_new, date(2023, 2, 15))]["cost_rub"] == Decimal("0.00")
    assert feb[(m_new, date(2023, 2, 28))]["consumption"] == Decimal("10")
    assert feb[(m_old, date(2023, 2, 15))]["tariff_version_id"] == f"t2_{suf}"

    january_rows = monthly(o1, "2023-01-01")
    by_resource = {row["resource"]: row for row in january_rows}
    electricity_month = by_resource[electricity]
    assert electricity_month["quantity"] == Decimal("1467")
    assert electricity_month["cost_rub"] == Decimal("65765.00")
    assert electricity_month["missing_tariff"] is False
    assert electricity_month["missing_area"] is False
    assert electricity_month["missing_weather"] is False
    assert electricity_month["complete"] is True
    assert electricity_month["interval_count"] == 3
    assert electricity_month["observed_through"] == date(2023, 1, 31)
    assert electricity_month["unit"] == "kWh"
    assert electricity_month["area_m2"] == Decimal("100")
    assert electricity_month["avg_t_mean"] == -5.0
    water_month = by_resource[water]
    assert water_month["quantity"] == Decimal("5.00")
    assert water_month["cost_rub"] is None
    assert water_month["missing_tariff"] is True
    assert water_month["complete"] is False
    # Rounded line costs are summed: 0.005 -> 0.01 per line gives 0.03, not 0.02.
    cheap_month = by_resource[cheap]
    assert cheap_month["quantity"] == Decimal("0.03")
    assert cheap_month["cost_rub"] == Decimal("0.03")

    february_rows = monthly(o1, "2023-02-01")
    electricity_feb = {row["resource"]: row for row in february_rows}[electricity]
    assert electricity_feb["quantity"] == Decimal("220")
    assert electricity_feb["cost_rub"] == Decimal("11000.00")

    # Another region keeps its own (missing) tariff; the backdated version does not leak.
    reg2_january = intervals(o2, "2023-01-01")
    reg2_row = next(row for row in reg2_january if row["meter_id"] == m_reg2)
    assert reg2_row["consumption"] == Decimal("10")
    assert reg2_row["cost_rub"] is None
    assert reg2_row["missing_tariff"] is True

    # The correction exists only once in the active interval projection.
    assert len([row for row in january if row["meter_id"] == m1]) == 2
    with admin.connect() as db:
        assert (
            db.scalar(text("SELECT count(*) FROM readings WHERE id = :id"), {"id": corrected}) == 1
        )


def test_b09_t03_interval_and_initial_value(b09_env) -> None:
    """T03 is checked before the test changes any revision or tariff version."""
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]
    resource = _add_resource(admin, suf, tag="t03", unit="kWh")
    _add_tariff(
        admin,
        tariff_id=f"t03_t_{suf}",
        region_code=b09_env["reg1"],
        resource=resource,
        price="42.50",
        valid_from="2023-01-01",
        reason="T03",
    )
    meter = f"t03_m_{suf}"
    _add_meter(admin, office_id=o1, meter_id=meter, resource=resource, unit="kWh", initial="0")
    _add_reading(
        admin, meter_id=meter, reading_id=f"t03_a_{suf}", reading_date="2023-01-01", value="100"
    )
    _add_reading(
        admin, meter_id=meter, reading_id=f"t03_b_{suf}", reading_date="2023-01-31", value="101.00"
    )
    # A channel whose first reading is synthetic starts from meters.initial_value.
    first_point = f"t03_first_{suf}"
    _add_meter(
        admin, office_id=o1, meter_id=first_point, resource=resource, unit="kWh", initial="100"
    )
    _add_reading(
        admin,
        meter_id=first_point,
        reading_id=f"t03_c_{suf}",
        reading_date="2023-01-31",
        value="101.00",
    )

    rows = {
        (row["meter_id"], row["reading_date"]): row
        for row in _intervals(admin, office=o1, month="2023-01-01")
    }
    t03 = rows[(meter, date(2023, 1, 31))]
    assert t03["previous_value"] == Decimal("100")
    assert t03["consumption"] == Decimal("1.00")
    assert t03["tariff_price"] == Decimal("42.50")
    assert t03["cost_rub"] == Decimal("42.50")
    assert t03["missing_tariff"] is False
    initial = rows[(first_point, date(2023, 1, 31))]
    assert initial["previous_value"] == Decimal("100")
    assert initial["consumption"] == Decimal("1.00")
    assert initial["cost_rub"] == Decimal("42.50")


def test_b09_series_stops_at_final_and_valid_to(b09_env) -> None:
    """An active reading after the final marker or after equipment.valid_to is excluded."""
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]
    resource = _add_resource(admin, suf, tag="bound", unit="kWh")
    _add_tariff(
        admin,
        tariff_id=f"bound_t_{suf}",
        region_code=b09_env["reg1"],
        resource=resource,
        price="42.50",
        valid_from="2023-01-01",
        reason="boundaries",
    )
    # The equipment validity outlives the final marker, so the final date is the boundary.
    ended = f"bound_final_{suf}"
    _add_meter(
        admin,
        office_id=o1,
        meter_id=ended,
        resource=resource,
        unit="kWh",
        initial="0",
        valid_to="2023-12-31",
    )
    _add_reading(
        admin, meter_id=ended, reading_id=f"bf1_{suf}", reading_date="2023-02-01", value="200"
    )
    _add_reading(
        admin,
        meter_id=ended,
        reading_id=f"bf2_{suf}",
        reading_date="2023-02-15",
        value="210",
        final=True,
    )
    _add_reading(
        admin, meter_id=ended, reading_id=f"bf3_{suf}", reading_date="2023-02-20", value="999"
    )
    # The channel validity date itself is included; later readings are not.
    retired = f"bound_valid_{suf}"
    _add_meter(
        admin,
        office_id=o1,
        meter_id=retired,
        resource=resource,
        unit="kWh",
        initial="0",
        valid_to="2023-03-10",
    )
    _add_reading(
        admin, meter_id=retired, reading_id=f"bv1_{suf}", reading_date="2023-03-01", value="500"
    )
    _add_reading(
        admin, meter_id=retired, reading_id=f"bv2_{suf}", reading_date="2023-03-10", value="510"
    )
    _add_reading(
        admin, meter_id=retired, reading_id=f"bv3_{suf}", reading_date="2023-03-20", value="520"
    )

    february = {
        (row["meter_id"], row["reading_date"]): row
        for row in _intervals(admin, office=o1, month="2023-02-01")
    }
    assert (ended, date(2023, 2, 20)) not in february
    assert february[(ended, date(2023, 2, 15))]["is_final"] is True
    # The final reading itself still contributes its interval and its cost.
    assert february[(ended, date(2023, 2, 15))]["consumption"] == Decimal("10")
    assert february[(ended, date(2023, 2, 15))]["cost_rub"] == Decimal("425.00")
    february_month = _monthly(admin, office=o1, month="2023-02-01")[resource]
    assert february_month["quantity"] == Decimal("210")
    assert february_month["cost_rub"] == Decimal("8925.00")

    march = {
        (row["meter_id"], row["reading_date"]): row
        for row in _intervals(admin, office=o1, month="2023-03-01")
    }
    assert (retired, date(2023, 3, 20)) not in march
    assert march[(retired, date(2023, 3, 10))]["consumption"] == Decimal("10")
    march_month = _monthly(admin, office=o1, month="2023-03-01")[resource]
    assert march_month["quantity"] == Decimal("510")
    assert march_month["cost_rub"] == Decimal("21675.00")


def test_b09_month_cost_is_null_when_a_zone_has_no_tariff(b09_env) -> None:
    """Two zones with 1 + 2 units: only the first has a tariff, so the group cost is NULL."""
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]
    resource = _add_resource(admin, suf, tag="bands", unit="kWh", bands=("default", "day"))
    _add_tariff(
        admin,
        tariff_id=f"bands_t_{suf}",
        region_code=b09_env["reg1"],
        resource=resource,
        price="42.50",
        valid_from="2023-01-01",
        band="day",
        reason="one zone only",
    )
    day_meter = f"bands_day_{suf}"
    base_meter = f"bands_base_{suf}"
    _add_meter(admin, office_id=o1, meter_id=day_meter, resource=resource, unit="kWh", band="day")
    _add_meter(
        admin, office_id=o1, meter_id=base_meter, resource=resource, unit="kWh", band="default"
    )
    _add_reading(
        admin, meter_id=day_meter, reading_id=f"bands_a_{suf}", reading_date="2023-01-31", value="1"
    )
    _add_reading(
        admin,
        meter_id=base_meter,
        reading_id=f"bands_b_{suf}",
        reading_date="2023-01-31",
        value="2",
    )
    by_meter = {row["meter_id"]: row for row in _intervals(admin, office=o1, month="2023-01-01")}
    assert by_meter[day_meter]["consumption"] == Decimal("1")
    assert by_meter[day_meter]["cost_rub"] == Decimal("42.50")
    assert by_meter[day_meter]["missing_tariff"] is False
    assert by_meter[base_meter]["consumption"] == Decimal("2")
    assert by_meter[base_meter]["cost_rub"] is None
    assert by_meter[base_meter]["missing_tariff"] is True

    month = _monthly(admin, office=o1, month="2023-01-01")[resource]
    assert month["quantity"] == Decimal("3")
    assert month["cost_rub"] is None
    assert month["missing_tariff"] is True


def test_b09_monthly_weather_coverage_and_channel_invariance(b09_env) -> None:
    """Monthly climate data is the city's daily series, independent of the intervals."""
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1, o3 = b09_env["o1"], b09_env["o3"]
    city = b09_env["city"]
    resource = _add_resource(admin, suf, tag="wx", unit="kWh")
    _add_tariff(
        admin,
        tariff_id=f"wx_t_{suf}",
        region_code=b09_env["reg1"],
        resource=resource,
        price="1.00",
        valid_from="2024-01-01",
        reason="weather",
    )
    first = f"wx1_{suf}"
    _add_meter(admin, office_id=o1, meter_id=first, resource=resource, unit="kWh")
    _add_reading(
        admin, meter_id=first, reading_id=f"wx1a_{suf}", reading_date="2024-01-31", value="10"
    )
    _add_reading(
        admin, meter_id=first, reading_id=f"wx1b_{suf}", reading_date="2024-02-29", value="20"
    )
    # A single weather day on the only January reading date is not a full climate series.
    _add_weather(admin, city=city, days=("2024-01-31",), t_mean="-3")
    # A complete leap-February series with a known mean of 15.
    with admin.begin() as db:
        for day, value in zip(_month_days(2024, 2), range(1, 30), strict=True):
            db.execute(
                text("INSERT INTO weather(city_id, date, t_mean) VALUES (:city, :day, :t)"),
                {"city": city, "day": date.fromisoformat(day), "t": Decimal(value)},
            )

    january = _monthly(admin, office=o1, month="2024-01-01")[resource]
    assert january["avg_t_mean"] == Decimal("-3")
    assert january["missing_weather"] is True
    assert january["complete"] is False
    january_rows = _intervals(admin, office=o1, month="2024-01-01")
    assert january_rows[0]["t_mean"] == Decimal("-3")
    assert january_rows[0]["area_m2"] == Decimal("100")

    february = _monthly(admin, office=o1, month="2024-02-01")[resource]
    assert february["avg_t_mean"] == Decimal("15")
    assert february["missing_weather"] is False
    assert february["complete"] is True
    february_rows = _intervals(admin, office=o1, month="2024-02-01")
    assert february_rows[0]["t_mean"] == Decimal("29")
    # LAG spans January, so the February interval is 20 - 10.
    february_quantity = february["quantity"]
    assert february_quantity == Decimal("10")

    # A second channel changes the physical sum but neither the mean nor the coverage.
    second = f"wx2_{suf}"
    _add_meter(admin, office_id=o1, meter_id=second, resource=resource, unit="kWh")
    _add_reading(
        admin, meter_id=second, reading_id=f"wx2a_{suf}", reading_date="2024-01-15", value="5"
    )
    _add_reading(
        admin, meter_id=second, reading_id=f"wx2b_{suf}", reading_date="2024-02-10", value="7"
    )
    january_after = _monthly(admin, office=o1, month="2024-01-01")[resource]
    february_after = _monthly(admin, office=o1, month="2024-02-01")[resource]
    assert january_after["quantity"] == Decimal("15")
    assert january_after["avg_t_mean"] == Decimal("-3")
    assert january_after["missing_weather"] is True
    assert january_after["complete"] is False
    # LAG spans January, so the second February interval is 7 - 5 = 2.
    assert february_after["quantity"] == february_quantity + Decimal("2")
    assert february_after["avg_t_mean"] == Decimal("15")
    assert february_after["missing_weather"] is False
    assert february_after["complete"] is True

    # An office without a city has no climate coverage even when the city series exists.
    no_city = f"wx3_{suf}"
    _add_meter(admin, office_id=o3, meter_id=no_city, resource=resource, unit="kWh")
    _add_reading(
        admin, meter_id=no_city, reading_id=f"wx3a_{suf}", reading_date="2024-02-29", value="4"
    )
    o3_february = _monthly(admin, office=o3, month="2024-02-01")[resource]
    assert o3_february["avg_t_mean"] is None
    assert o3_february["missing_weather"] is True
    assert o3_february["complete"] is False


def test_b09_numeric_measurements_must_be_finite(b09_env) -> None:
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]
    resource = _add_resource(admin, suf, tag="finite", unit="kWh")
    zero = f"finite_zero_{suf}"
    _add_tariff(
        admin,
        tariff_id=zero,
        region_code=b09_env["reg1"],
        resource=resource,
        price="0",
        valid_from="2023-06-01",
        reason="zero price stays valid",
    )
    with admin.connect() as db:
        assert db.scalar(text("SELECT price FROM tariffs WHERE id = :id"), {"id": zero}) == Decimal(
            "0"
        )

    non_finite = ("'NaN'", "'Infinity'", "'-Infinity'")
    for index, literal in enumerate(non_finite):
        _expect_integrity_error(
            admin,
            f"""
                INSERT INTO tariffs(id, region_code, resource, price, unit, valid_from)
                VALUES (:id, :region, :resource, {literal}::numeric, 'kWh', DATE '2023-07-01')
            """,
            {"id": f"finite_t{index}_{suf}", "region": b09_env["reg1"], "resource": resource},
        )

    equipment_id = f"finite_eq_{suf}"
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO equipment(id, office_id, kind, valid_from)
                VALUES (:id, :office, 'meter', DATE '2020-01-01')
            """),
            {"id": equipment_id, "office": o1},
        )
    for literal in non_finite:
        _expect_integrity_error(
            admin,
            f"""
                INSERT INTO meters(meter_id, office_id, resource, unit, serial, installed_at,
                  initial_value)
                VALUES (:id, :office, :resource, 'kWh', '1', DATE '2020-01-01',
                  {literal}::numeric)
            """,
            {"id": equipment_id, "office": o1, "resource": resource},
        )

    channel = f"finite_m_{suf}"
    _add_meter(admin, office_id=o1, meter_id=channel, resource=resource, unit="kWh")
    for index, literal in enumerate(non_finite):
        _expect_integrity_error(
            admin,
            f"""
                INSERT INTO readings(id, reading_id, revision_no, meter_id, reading_date, value,
                  source)
                VALUES (:id, :reading, 1, :meter, DATE '2023-06-01', {literal}::numeric,
                  'manual')
            """,
            {"id": f"finite_rd_{index}_{suf}", "reading": f"finite_rd_{index}", "meter": channel},
        )

    for index, literal in enumerate(non_finite):
        _expect_integrity_error(
            admin,
            f"""
                INSERT INTO weather(city_id, date, t_mean)
                VALUES (:city, DATE '2023-06-0{index + 1}', {literal}::numeric)
            """,
            {"city": b09_env["city"]},
        )
    with admin.connect() as db:
        assert (
            db.scalar(
                text("""
                    SELECT data_type FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'weather'
                      AND column_name = 't_mean'
                """)
            )
            == "numeric"
        )


# ---------------------------------------------------------------------------
# Criterion 6 — catalogue integration (units and tariff bands)
# ---------------------------------------------------------------------------


def test_b09_catalogue_references_and_serialization(b09_env, monkeypatch) -> None:
    client: TestClient = b09_env["client"]
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]

    def create_resource(name: str, unit: str, bands: list[str]) -> dict:
        csrf = _login(client, b09_env["u_a"])
        response = client.post(
            "/api/v1/directories/resource/entries",
            json={
                "name": f"{name} {suf}",
                "unit": unit,
                "tariff_bands": bands,
                "reason": "B09 resource",
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
        )
        assert response.status_code == 201, response.text
        return response.json()

    def patch_resource(entry_id: str, payload: dict, if_match: str):
        csrf = _login(client, b09_env["u_a"])
        return client.patch(
            f"/api/v1/directories/resource/entries/{entry_id}",
            json={"reason": "B09 catalogue", **payload},
            headers={"X-CSRF-Token": csrf, "If-Match": if_match},
        )

    unused = create_resource("Unused", "Gcal", ["default", "day"])
    changed = patch_resource(unused["id"], {"unit": "m3"}, '"1"')
    assert changed.status_code == 200, changed.text
    assert changed.json()["unit"] == "m3"
    assert changed.json()["version"] == 2

    used = create_resource("Used", "Gcal", ["default", "day", "night"])
    _add_meter(
        admin,
        office_id=o1,
        meter_id=f"cat_meter_{suf}",
        resource=used["id"],
        unit="Gcal",
        band="day",
    )
    blocked_unit = patch_resource(used["id"], {"unit": "m3"}, '"1"')
    assert blocked_unit.status_code == 409, blocked_unit.text
    assert _code(blocked_unit) == "CATALOGUE_IN_USE"
    # Sending the original unit again is allowed.
    same_unit = patch_resource(used["id"], {"unit": "Gcal"}, '"1"')
    assert same_unit.status_code == 200, same_unit.text
    assert same_unit.json()["unit"] == "Gcal"
    # Removing the used band is blocked; removing an unused band is allowed.
    remove_used = patch_resource(used["id"], {"tariff_bands": ["default", "night"]}, '"2"')
    assert remove_used.status_code == 409
    assert _code(remove_used) == "CATALOGUE_IN_USE"
    remove_unused = patch_resource(used["id"], {"tariff_bands": ["default", "day"]}, '"2"')
    assert remove_unused.status_code == 200, remove_unused.text
    assert remove_unused.json()["tariff_bands"] == ["default", "day"]
    # A tariff row protects its band as well.
    _add_tariff(
        admin,
        tariff_id=f"cat_t_{suf}",
        region_code=b09_env["reg1"],
        resource=used["id"],
        price="10.00",
        valid_from="2023-01-01",
        unit="Gcal",
    )
    remove_tariff_band = patch_resource(used["id"], {"tariff_bands": ["day"]}, '"3"')
    assert remove_tariff_band.status_code == 409, remove_tariff_band.text

    # A concurrent new reference blocks the catalogue change and then makes it a conflict.
    concurrent = create_resource("Concurrent", "Gcal", ["default"])
    started = threading.Event()
    outcome: dict = {}

    def patch_while_locked():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b09_env["u_a"])
            started.set()
            outcome["response"] = race_client.patch(
                f"/api/v1/directories/resource/entries/{concurrent['id']}",
                json={"unit": "m3", "reason": "B09 concurrent"},
                headers={"X-CSRF-Token": token, "If-Match": '"1"'},
            )

    with admin.begin() as db:
        lock_resource_for_reference(
            db, resource=concurrent["id"], unit="Gcal", tariff_band="default"
        )
        _add_meter_in_session(
            db,
            office_id=o1,
            meter_id=f"cat_conc_{suf}",
            resource=concurrent["id"],
            unit="Gcal",
        )
        thread = threading.Thread(target=patch_while_locked)
        thread.start()
        assert started.wait(timeout=10)
        time.sleep(1.0)
        serialized = thread.is_alive()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert serialized, "directory PATCH did not wait for the reference lock"
    blocked = outcome["response"]
    assert blocked.status_code == 409, blocked.text
    assert _code(blocked) == "CATALOGUE_IN_USE"
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT unit FROM dictionary_items WHERE id = :id"), {"id": concurrent["id"]}
            )
            == "Gcal"
        )
        # The new reference is rejected with the old unit after the catalogue kept Gcal.
        with pytest.raises(HTTPException) as stale_unit:
            lock_resource_for_reference(
                db, resource=concurrent["id"], unit="m3", tariff_band="default"
            )
        assert stale_unit.value.status_code == 422


def test_b09_base_band_for_b07_and_catalogue_resources(b09_env) -> None:
    """The implicit default band applies to B07 resources and empty catalogue lists."""
    client: TestClient = b09_env["client"]
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]

    def create_resource(name: str, unit: str, bands: list[str] | None) -> dict:
        csrf = _login(client, b09_env["u_a"])
        payload: dict = {"name": f"{name} {suf}", "unit": unit, "reason": "B09 base band"}
        if bands is not None:
            payload["tariff_bands"] = bands
        response = client.post(
            "/api/v1/directories/resource/entries",
            json=payload,
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
        )
        assert response.status_code == 201, response.text
        return response.json()

    def patch_resource(entry_id: str, payload: dict, if_match: str):
        csrf = _login(client, b09_env["u_a"])
        return client.patch(
            f"/api/v1/directories/resource/entries/{entry_id}",
            json={"reason": "B09 base band", **payload},
            headers={"X-CSRF-Token": csrf, "If-Match": if_match},
        )

    # A resource row created before B09 has no tariff_bands value at all.
    legacy = f"res_legacy_{suf}"
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO dictionary_items(id, dictionary, code, name, unit)
                VALUES (:id, 'resource', :code, :name, 'kWh')
            """),
            {"id": legacy, "code": f"legacy-{suf}", "name": f"Legacy {suf}"},
        )
    with admin.begin() as db:
        locked = lock_resource_for_reference(db, resource=legacy, unit="kWh")
        assert locked["tariff_bands"] is None
        with pytest.raises(HTTPException) as foreign_zone:
            lock_resource_for_reference(db, resource=legacy, unit="kWh", tariff_band="night")
        assert foreign_zone.value.status_code == 422

    # A catalogue resource created without a list stores [] and behaves identically.
    empty = create_resource("Empty list", "kWh", None)
    assert empty["tariff_bands"] == []
    with admin.begin() as db:
        lock_resource_for_reference(db, resource=empty["id"], unit="kWh", tariff_band="default")
        with pytest.raises(HTTPException) as unknown_zone:
            lock_resource_for_reference(db, resource=empty["id"], unit="kWh", tariff_band="day")
        assert unknown_zone.value.status_code == 422

    # Reference checks and catalogue_reference_in_use share the implicit-default rule.
    _add_meter(admin, office_id=o1, meter_id=f"legacy_m_{suf}", resource=legacy, unit="kWh")
    _add_meter(admin, office_id=o1, meter_id=f"empty_m_{suf}", resource=empty["id"], unit="kWh")
    implicit_removed = patch_resource(legacy, {"tariff_bands": ["day"]}, '"1"')
    assert implicit_removed.status_code == 409, implicit_removed.text
    assert _code(implicit_removed) == "CATALOGUE_IN_USE"
    empty_removed = patch_resource(empty["id"], {"tariff_bands": ["night"]}, '"1"')
    assert empty_removed.status_code == 409, empty_removed.text
    assert _code(empty_removed) == "CATALOGUE_IN_USE"

    # Keeping default in the explicit list is allowed; removing it after use is not.
    kept = patch_resource(empty["id"], {"tariff_bands": ["default", "night"]}, '"1"')
    assert kept.status_code == 200, kept.text
    assert kept.json()["tariff_bands"] == ["default", "night"]
    dropped_unused = patch_resource(empty["id"], {"tariff_bands": ["default"]}, '"2"')
    assert dropped_unused.status_code == 200, dropped_unused.text
    dropped_used = patch_resource(empty["id"], {"tariff_bands": ["night"]}, '"3"')
    assert dropped_used.status_code == 409, dropped_used.text
    assert _code(dropped_used) == "CATALOGUE_IN_USE"
    # Returning to the implicit empty list keeps default and is allowed.
    implicit_again = patch_resource(empty["id"], {"tariff_bands": []}, '"3"')
    assert implicit_again.status_code == 200, implicit_again.text
    assert implicit_again.json()["tariff_bands"] == []

    # A historical tariff version alone protects the band it references.
    tariff_only = f"res_tariff_{suf}"
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO dictionary_items(id, dictionary, code, name, unit)
                VALUES (:id, 'resource', :code, :name, 'kWh')
            """),
            {"id": tariff_only, "code": f"tariff-only-{suf}", "name": f"Tariff {suf}"},
        )
    _add_tariff(
        admin,
        tariff_id=f"legacy_t_{suf}",
        region_code=b09_env["reg1"],
        resource=tariff_only,
        price="10.00",
        valid_from="2023-01-01",
        band="default",
    )
    historical = patch_resource(tariff_only, {"tariff_bands": ["day"]}, '"1"')
    assert historical.status_code == 409, historical.text
    assert _code(historical) == "CATALOGUE_IN_USE"


def _add_meter_in_session(
    db: Session,
    *,
    office_id: str,
    meter_id: str,
    resource: str,
    unit: str,
    band: str = "default",
) -> None:
    db.execute(
        text("""
            INSERT INTO equipment(id, office_id, kind, serial, valid_from)
            VALUES (:id, :office, 'meter', '12345678', DATE '2020-01-01')
        """),
        {"id": meter_id, "office": office_id},
    )
    db.execute(
        text("""
            INSERT INTO meters(meter_id, office_id, resource, unit, serial, installed_at,
              initial_value, tariff_band)
            VALUES (:id, :office, :resource, :unit, '12345678', DATE '2020-01-01', 0, :band)
        """),
        {
            "id": meter_id,
            "office": office_id,
            "resource": resource,
            "unit": unit,
            "band": band,
        },
    )


# ---------------------------------------------------------------------------
# Criterion 7 — equipment custom values
# ---------------------------------------------------------------------------


def test_b09_equipment_custom_values(b09_env) -> None:
    client: TestClient = b09_env["client"]
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1, o3 = b09_env["o1"], b09_env["o3"]

    def create_field(value_type: str, tag: str) -> dict:
        csrf = _login(client, b09_env["u_a"])
        response = client.post(
            "/api/v1/custom-fields",
            json={
                "name": f"{tag} {suf}",
                "entity_type": "equipment",
                "value_type": value_type,
                "writer_roles": ["Z"],
                "reason": "B09 equipment field",
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
        )
        assert response.status_code == 201, response.text
        return response.json()

    date_field = create_field("date", "Поверка")
    number_field = create_field("number", "Наработка")

    own, other, foreign, retired, closed = (f"eq{i}_{suf}" for i in range(1, 6))
    for equipment_id, office_id, valid_to in (
        (own, o1, None),
        (other, o3, None),
        (foreign, b09_env["o2"], None),
        (retired, o1, "2021-01-01"),
        (closed, b09_env["o_closed"], None),
    ):
        with admin.begin() as db:
            db.execute(
                text("""
                    INSERT INTO equipment(id, office_id, kind, serial, valid_from, valid_to)
                    VALUES (:id, :office, 'boiler', 'ABC', DATE '2020-01-01', :valid_to)
                """),
                {
                    "id": equipment_id,
                    "office": office_id,
                    "valid_to": date.fromisoformat(valid_to) if valid_to else None,
                },
            )

    def values(equipment_id: str):
        return client.get(f"/api/v1/entities/equipment/{equipment_id}/custom-values")

    def put(equipment_id: str, field_id: str, value, **headers):
        return client.put(
            f"/api/v1/entities/equipment/{equipment_id}/custom-values/{field_id}",
            json={"value": value, "reason": "B09 equipment value"},
            headers={**headers},
        )

    _login(client, b09_env["u_e"])
    own_values = values(own)
    assert own_values.status_code == 200, own_values.text
    own_items = {item["field"]["id"]: item for item in own_values.json()["items"]}
    assert own_items[date_field["id"]]["value"] is None
    assert own_items[date_field["id"]]["version"] is None
    assert own_items[date_field["id"]]["can_write"] is False
    csrf_e = _login(client, b09_env["u_e"])
    assert (
        put(
            own, date_field["id"], "2026-11-26", **{"X-CSRF-Token": csrf_e, "If-None-Match": "*"}
        ).status_code
        == 403
    )
    assert values(other).status_code == 404
    assert values(foreign).status_code == 404
    assert (
        put(
            foreign,
            date_field["id"],
            "2026-11-26",
            **{"X-CSRF-Token": csrf_e, "If-None-Match": "*"},
        ).status_code
        == 404
    )

    csrf_z = _login(client, b09_env["u_z"])
    no_precondition = put(own, date_field["id"], "2026-11-26", **{"X-CSRF-Token": csrf_z})
    assert no_precondition.status_code == 428
    written = put(
        own, date_field["id"], "2026-11-26", **{"X-CSRF-Token": csrf_z, "If-None-Match": "*"}
    )
    assert written.status_code == 200, written.text
    assert written.headers["etag"] == '"1"'
    assert written.json()["version"] == 1
    assert (
        put(
            own, date_field["id"], "2026-11-27", **{"X-CSRF-Token": csrf_z, "If-None-Match": "*"}
        ).status_code
        == 412
    )
    replaced = put(
        own, date_field["id"], "2026-11-27", **{"X-CSRF-Token": csrf_z, "If-Match": '"1"'}
    )
    assert replaced.status_code == 200
    assert replaced.json()["version"] == 2
    # Another equipment card in the same zone is writable; the foreign one is not.
    assert (
        put(
            other, date_field["id"], "2026-11-26", **{"X-CSRF-Token": csrf_z, "If-None-Match": "*"}
        ).status_code
        == 200
    )
    assert (
        put(
            foreign,
            date_field["id"],
            "2026-11-26",
            **{"X-CSRF-Token": csrf_z, "If-None-Match": "*"},
        ).status_code
        == 404
    )
    # A rejected foreign write leaves the value and the audit log untouched.
    with admin.connect() as db:
        assert db.scalar(text("SELECT custom FROM equipment WHERE id = :id"), {"id": foreign}) == {}
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE entity_id = :id "
                    "AND entity_type = 'equipment_custom_value'"
                ),
                {"id": foreign},
            )
            == 0
        )

    retired_values = values(retired)
    assert retired_values.status_code == 200
    retired_items = {item["field"]["id"]: item for item in retired_values.json()["items"]}
    assert retired_items[date_field["id"]]["can_write"] is False
    inactive = put(
        retired, date_field["id"], "2026-11-26", **{"X-CSRF-Token": csrf_z, "If-None-Match": "*"}
    )
    assert inactive.status_code == 409
    assert _code(inactive) == "EQUIPMENT_INACTIVE"
    closed_values = values(closed)
    closed_items = {item["field"]["id"]: item for item in closed_values.json()["items"]}
    assert closed_items[date_field["id"]]["can_write"] is False
    closed_write = put(
        closed, date_field["id"], "2026-11-26", **{"X-CSRF-Token": csrf_z, "If-None-Match": "*"}
    )
    assert closed_write.status_code == 409
    assert _code(closed_write) == "BRANCH_INACTIVE"
    with admin.connect() as db:
        for equipment_id in (retired, closed):
            assert (
                db.scalar(text("SELECT custom FROM equipment WHERE id = :id"), {"id": equipment_id})
                == {}
            )
            assert (
                db.scalar(
                    text(
                        "SELECT count(*) FROM audit_events WHERE entity_id = :id "
                        "AND entity_type = 'equipment_custom_value'"
                    ),
                    {"id": equipment_id},
                )
                == 0
            )

    # E sees the value written by Z without the write right.
    _login(client, b09_env["u_e"])
    read_by_e = values(own)
    e_items = {item["field"]["id"]: item for item in read_by_e.json()["items"]}
    assert e_items[date_field["id"]]["value"] == "2026-11-27"
    assert e_items[date_field["id"]]["can_write"] is False

    # A card that moves out of the viewer's office scope disappears from the ID read.
    moved = f"eqmoved_{suf}"
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO equipment(id, office_id, kind, serial, valid_from)
                VALUES (:id, :office, 'boiler', 'MOVED', DATE '2020-01-01')
            """),
            {"id": moved, "office": o1},
        )
    assert values(moved).status_code == 200
    with admin.begin() as db:
        db.execute(
            text("UPDATE equipment SET office_id = :office WHERE id = :id"),
            {"id": moved, "office": b09_env["o2"]},
        )
    assert values(moved).status_code == 404
    assert values(f"missing_{suf}").status_code == 404

    # has_values is reflected in the definition list and blocks a type change.
    csrf_a = _login(client, b09_env["u_a"])
    fields = client.get("/api/v1/custom-fields", params={"entity_type": "equipment"})
    listed = {item["id"]: item for item in fields.json()["items"]}
    assert listed[date_field["id"]]["has_values"] is True
    blocked = client.patch(
        f"/api/v1/custom-fields/{date_field['id']}",
        json={"value_type": "text", "reason": "type change"},
        headers={"X-CSRF-Token": csrf_a, "If-Match": '"1"'},
    )
    assert blocked.status_code == 409
    assert _code(blocked) == "FIELD_IN_USE"
    blocked_entity = client.patch(
        f"/api/v1/custom-fields/{date_field['id']}",
        json={"entity_type": "branch", "reason": "entity change"},
        headers={"X-CSRF-Token": csrf_a, "If-Match": '"1"'},
    )
    assert blocked_entity.status_code == 409

    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT custom -> :fid ->> 'value' FROM equipment WHERE id = :id"),
                {"fid": date_field["id"], "id": own},
            )
            == "2026-11-27"
        )
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE entity_id = :id "
                    "AND entity_type = 'equipment_custom_value'"
                ),
                {"id": own},
            )
            == 2
        )
        assert db.scalar(text("SELECT custom FROM offices WHERE office_id = :id"), {"id": o1}) == {}

    # First value vs. definition type change: one command wins, storage stays consistent.
    race_equipment = f"eqrace_{suf}"
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO equipment(id, office_id, kind, serial, valid_from)
                VALUES (:id, :office, 'boiler', 'RACE', DATE '2020-01-01')
            """),
            {"id": race_equipment, "office": o1},
        )
    barrier = threading.Barrier(2)

    def change_type():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b09_env["u_a"])
            barrier.wait(timeout=10)
            return race_client.patch(
                f"/api/v1/custom-fields/{number_field['id']}",
                json={"value_type": "boolean", "reason": "B09 race type"},
                headers={"X-CSRF-Token": token, "If-Match": '"1"'},
            )

    def write_first():
        with TestClient(create_app()) as race_client:
            token = _login(race_client, b09_env["u_z"])
            barrier.wait(timeout=10)
            return race_client.put(
                f"/api/v1/entities/equipment/{race_equipment}/custom-values/{number_field['id']}",
                json={"value": "42.50", "reason": "B09 race value"},
                headers={"X-CSRF-Token": token, "If-None-Match": "*"},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        patch_future = pool.submit(change_type)
        put_future = pool.submit(write_first)
        patch_response = patch_future.result(timeout=30)
        put_response = put_future.result(timeout=30)
    assert {patch_response.status_code, put_response.status_code} in ({200, 409}, {200, 422})
    with admin.connect() as db:
        value_type = db.scalar(
            text("SELECT value_type FROM custom_field_definitions WHERE id = :id"),
            {"id": number_field["id"]},
        )
        stored = db.scalar(
            text("SELECT custom -> :fid FROM equipment WHERE id = :id"),
            {"fid": number_field["id"], "id": race_equipment},
        )
    if patch_response.status_code == 200:
        assert put_response.status_code == 422
        assert value_type == "boolean"
        assert stored is None
    else:
        assert patch_response.status_code == 409
        assert put_response.status_code == 200
        assert value_type == "number"
        assert stored is not None and stored["value"] == "42.50"


def test_b09_r2_custom_values_read_is_one_scope_snapshot(b09_env) -> None:
    """A move or zone change between the old check and read cannot leak or hide data."""
    client: TestClient = b09_env["client"]
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1, o3 = b09_env["o1"], b09_env["o3"]
    zone_id = b09_env["zone_id"]

    def create_field(tag: str) -> dict:
        csrf = _login(client, b09_env["u_a"])
        response = client.post(
            "/api/v1/custom-fields",
            json={
                "name": f"R2 {tag} {suf}",
                "entity_type": "equipment",
                "value_type": "text",
                "writer_roles": ["Z"],
                "reason": "R2 scope snapshot",
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": _idem()},
        )
        assert response.status_code == 201, response.text
        return response.json()

    first_field = create_field("first")
    second_field = create_field("second")
    values = {first_field["id"]: "kept-1", second_field["id"]: "kept-2"}

    moved, zoned, empty = (f"r2_{tag}_{suf}" for tag in ("moved", "zoned", "empty"))
    with admin.begin() as db:
        for equipment_id in (moved, zoned, empty):
            db.execute(
                text("""
                    INSERT INTO equipment(id, office_id, kind, serial, valid_from)
                    VALUES (:id, :office, 'boiler', 'R2', DATE '2020-01-01')
                """),
                {"id": equipment_id, "office": o1},
            )
        for equipment_id in (moved, zoned):
            db.execute(
                text("UPDATE equipment SET custom = CAST(:custom AS jsonb) WHERE id = :id"),
                {
                    "id": equipment_id,
                    "custom": json.dumps(
                        {
                            field_id: {"value": value, "version": 1}
                            for field_id, value in values.items()
                        }
                    ),
                },
            )

    def read(equipment_id: str):
        return client.get(f"/api/v1/entities/equipment/{equipment_id}/custom-values")

    # Before the scope changes both contexts read the values; only Z may write them.
    _login(client, b09_env["u_e"])
    readable_e = read(zoned)
    assert readable_e.status_code == 200, readable_e.text
    e_items = {item["field"]["id"]: item for item in readable_e.json()["items"]}
    assert e_items[first_field["id"]]["value"] == "kept-1"
    assert e_items[first_field["id"]]["can_write"] is False

    _login(client, b09_env["u_z"])
    readable_z = read(zoned)
    assert readable_z.status_code == 200, readable_z.text
    z_items = {item["field"]["id"]: item for item in readable_z.json()["items"]}
    assert [item["field"]["id"] for item in readable_z.json()["items"]] == sorted(
        [first_field["id"], second_field["id"]]
    )
    assert z_items[first_field["id"]]["value"] == "kept-1"
    assert z_items[second_field["id"]]["value"] == "kept-2"
    assert z_items[first_field["id"]]["can_write"] is True

    # Deterministic reproduction of the old check-then-read window. The listener fires
    # just before the handler's value query runs, commits the migration-owner change in
    # another transaction and only then lets that query execute. No sleeps are used.
    app_engine = client.app.state.app_state.engine
    assert app_engine is not None

    def read_while_changing_scope(equipment_id: str, change):
        injected = {"done": False}

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            if injected["done"] or "custom -> d.id" not in statement:
                return
            injected["done"] = True
            with admin.begin() as db:
                change(db)

        event.listen(app_engine, "before_cursor_execute", before_cursor_execute)
        try:
            response = read(equipment_id)
        finally:
            event.remove(app_engine, "before_cursor_execute", before_cursor_execute)
        return response, injected["done"]

    # Move case: the old handler answered 200 with an empty list because its second
    # query joined the stale office instead of rejecting the moved card.
    _login(client, b09_env["u_e"])
    moved_read, injected = read_while_changing_scope(
        moved,
        lambda db: db.execute(
            text("UPDATE equipment SET office_id = :office WHERE id = :id"),
            {"id": moved, "office": o3},
        ),
    )
    assert injected is True, "the value query was never executed"
    assert moved_read.status_code == 404, moved_read.text
    assert _code(moved_read) == "NOT_FOUND"
    assert "items" not in moved_read.json()

    # Zone case: the old handler returned the values and the stale can_write because
    # its second query never re-checked the zone.
    _login(client, b09_env["u_z"])
    zoned_read, injected = read_while_changing_scope(
        zoned,
        lambda db: db.execute(
            text("UPDATE offices SET zone_id = NULL WHERE office_id = :id"), {"id": o1}
        ),
    )
    assert injected is True, "the value query was never executed"
    assert zoned_read.status_code == 404, zoned_read.text
    assert _code(zoned_read) == "NOT_FOUND"
    assert "items" not in zoned_read.json()

    # Restore the zone so archived values and the empty list stay readable.
    with admin.begin() as db:
        db.execute(
            text("UPDATE offices SET zone_id = :zone WHERE office_id = :id"),
            {"zone": zone_id, "id": o1},
        )

    # Archived fields keep their stored values and order, but never remain writable.
    csrf_a = _login(client, b09_env["u_a"])
    for field in (first_field, second_field):
        archived = client.post(
            f"/api/v1/custom-fields/{field['id']}/archive",
            json={"reason": "R2 archive"},
            headers={"X-CSRF-Token": csrf_a, "If-Match": '"1"', "Idempotency-Key": _idem()},
        )
        assert archived.status_code == 200, archived.text
    _login(client, b09_env["u_z"])
    archived_read = read(zoned)
    assert archived_read.status_code == 200, archived_read.text
    archived_items = archived_read.json()["items"]
    assert [item["field"]["id"] for item in archived_items] == sorted(
        [first_field["id"], second_field["id"]]
    )
    for item in archived_items:
        assert item["field"]["archived"] is True
        assert item["value"] == values[item["field"]["id"]]
        assert item["can_write"] is False

    # An accessible card with no visible definitions is a 200 with an empty list.
    empty_read = read(empty)
    assert empty_read.status_code == 200, empty_read.text
    assert empty_read.json() == {"items": []}


# ---------------------------------------------------------------------------
# Criterion 4 — D07 data
# ---------------------------------------------------------------------------


def test_b09_d07_baselines_indicators_and_mv(b09_env) -> None:
    admin = b09_env["admin"]
    suf = b09_env["suffix"]
    o1 = b09_env["o1"]
    reg1 = b09_env["reg1"]
    resource = _add_resource(admin, suf, tag="d07", unit="kWh")
    _add_weather(admin, city=b09_env["city"], days=("2023-01-31",), t_mean="-7.5")
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO baselines(id, office_id, resource, training_from, training_to,
                  version, parameters, cv_rmse, nmbe, is_reliable)
                VALUES (:id, :office, :resource, DATE '2022-01-01', DATE '2022-12-31',
                  1, '{"model": "synthetic"}'::jsonb, 0.12, -0.01, true)
            """),
            {"id": f"bl_{suf}", "office": o1, "resource": resource},
        )
        db.execute(
            text("""
                INSERT INTO energy_indicators(office_id, resource, year, unit,
                  normalized_quantity, quantity_per_m2, heat_characteristic, norm,
                  deviation, energy_class, quality_reason)
                VALUES (:office, :resource, 2023, 'kWh', 120.5, 1.205, 0.42, 118.0,
                  2.1, NULL, 'Методика энергокласса не утверждена')
            """),
            {"office": o1, "resource": resource},
        )
        db.execute(
            text("""
                INSERT INTO mv_results(id, job_id, job_cycle, office_id, resource, unit,
                  baseline_from, baseline_to, measured_from, measured_to,
                  forecast_quantity, actual_quantity, savings_quantity,
                  forecast_cost_rub, actual_cost_rub, savings_rub,
                  tariff_origin, calculation_version)
                VALUES (:id, 'job-1', 1, :office, :resource, 'kWh',
                  DATE '2023-01-01', DATE '2023-12-31', DATE '2024-01-01', DATE '2024-06-30',
                  50, 35, 15, 500.00, 350.00, 150.00, 'catalog', 1)
            """),
            {"id": f"mv_{suf}", "office": o1, "resource": resource},
        )
    with admin.connect() as db:
        baseline = (
            db.execute(text("SELECT * FROM baselines WHERE id = :id"), {"id": f"bl_{suf}"})
            .mappings()
            .one()
        )
        assert baseline["is_reliable"] is True
        assert baseline["parameters"] == {"model": "synthetic"}
        assert baseline["cv_rmse"] == Decimal("0.12")
        assert baseline["nmbe"] == Decimal("-0.01")
        indicator = (
            db.execute(
                text("SELECT * FROM energy_indicators WHERE office_id = :office AND year = 2023"),
                {"office": o1},
            )
            .mappings()
            .one()
        )
        assert indicator["energy_class"] is None
        assert indicator["quality_reason"]
        assert indicator["unit"] == "kWh"
        assert indicator["normalized_quantity"] == Decimal("120.5")
        mv = (
            db.execute(text("SELECT * FROM mv_results WHERE id = :id"), {"id": f"mv_{suf}"})
            .mappings()
            .one()
        )
        assert mv["unit"] == "kWh"
        assert mv["savings_quantity"] == Decimal("15")
        assert mv["savings_rub"] == Decimal("150.00")
        assert mv["calculation_version"] == 1
        assert (
            db.scalar(
                text(
                    "SELECT t_mean FROM weather WHERE city_id = :city AND date = DATE '2023-01-31'"
                ),
                {"city": b09_env["city"]},
            )
            == -7.5
        )
        assert (
            db.scalar(
                text(
                    "SELECT region_code FROM weather w JOIN climate_cities c USING (city_id) "
                    "WHERE c.city_id = :city LIMIT 1"
                ),
                {"city": b09_env["city"]},
            )
            == reg1
        )

    # A null energy class requires a quality reason.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO energy_indicators(office_id, resource, year, unit)
            VALUES (:office, :resource, 2024, 'kWh')
        """,
        {"office": o1, "resource": resource},
    )
    # Period ordering and baseline training range are enforced.
    _expect_integrity_error(
        admin,
        """
            INSERT INTO baselines(id, office_id, resource, training_from, training_to)
            VALUES (:id, :office, :resource, DATE '2023-12-31', DATE '2023-01-01')
        """,
        {"id": f"badbl_{suf}", "office": o1, "resource": resource},
    )
    _expect_integrity_error(
        admin,
        """
            INSERT INTO mv_results(id, job_id, job_cycle, office_id, resource, unit,
              baseline_from, baseline_to, measured_from, measured_to)
            VALUES (:id, 'job-2', 1, :office, :resource, 'kWh',
              DATE '2023-01-01', DATE '2023-12-31', DATE '2024-02-01', DATE '2024-01-01')
        """,
        {"id": f"badmv_{suf}", "office": o1, "resource": resource},
    )


# ---------------------------------------------------------------------------
# Criterion 8 — migration privileges
# ---------------------------------------------------------------------------


def test_b09_runtime_privileges_are_exact(b09_env) -> None:
    app_engine = b09_env["app_engine"]
    admin = b09_env["admin"]
    role = app_engine.url.username
    quoted = admin.dialect.identifier_preparer.quote_identifier

    expected_tables = {
        "equipment": {"SELECT", "INSERT", "UPDATE"},
        "meters": {"SELECT", "INSERT"},
        "readings": {"SELECT", "INSERT", "UPDATE"},
        "reading_periods": {"SELECT"},
        "tariffs": {"SELECT"},
        "weather": {"SELECT"},
        "baselines": {"SELECT"},
        "energy_indicators": {"SELECT"},
        "mv_results": {"SELECT"},
        "visitor_counts": {"SELECT", "INSERT", "UPDATE"},
        "comfort_reports": {"SELECT", "INSERT"},
        "attachments": {"SELECT", "INSERT"},
        "attachment_links": {"SELECT", "INSERT", "UPDATE"},
        "v_consumption_intervals": {"SELECT"},
        "v_monthly_consumption": {"SELECT"},
    }
    expected_columns = {
        ("meters", "serial"): {"UPDATE"},
        ("reading_periods", "id"): {"INSERT"},
        ("reading_periods", "office_id"): {"INSERT"},
        ("reading_periods", "month"): {"INSERT"},
        ("reading_periods", "created_at"): {"INSERT"},
        ("reading_periods", "updated_at"): {"INSERT"},
        ("users", "full_name"): {"UPDATE"},
        ("users", "position"): {"UPDATE"},
        ("users", "work_email"): {"UPDATE"},
        ("users", "normalized_email"): {"UPDATE"},
        ("users", "notifications_enabled"): {"UPDATE"},
        ("users", "version"): {"UPDATE"},
        ("users", "updated_at"): {"UPDATE"},
    }
    with admin.connect() as db:
        granted = {}
        for table in expected_tables:
            granted[table] = {
                row[0]
                for row in db.execute(
                    text(
                        "SELECT privilege_type FROM information_schema.role_table_grants "
                        "WHERE grantee = :role AND table_name = :table"
                    ),
                    {"role": role, "table": table},
                )
            }
        assert granted == expected_tables
        actual_columns: dict[tuple[str, str], set[str]] = {}
        for relname, attname, privilege in db.execute(
            text("""
                SELECT c.relname, a.attname, p.privilege_type
                FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                CROSS JOIN LATERAL aclexplode(a.attacl) p
                WHERE n.nspname = 'public'
                  AND p.grantee = (SELECT oid FROM pg_roles WHERE rolname = :role)
            """),
            {"role": role},
        ).all():
            actual_columns.setdefault((relname, attname), set()).add(privilege)
        assert actual_columns == expected_columns
        assert limited_runtime_role(db, role) is True
        for table in expected_tables:
            db.execute(text(f"SELECT * FROM {table} LIMIT 0"))

    suf = b09_env["suffix"]
    office = b09_env["o1"]
    privileged_equipment = f"priv_eq_{suf}"
    with admin.begin() as db:
        db.execute(
            text("""
                INSERT INTO equipment(id, office_id, kind, serial, valid_from)
                VALUES (:id, :office, 'boiler', 'PRIV', DATE '2020-01-01')
            """),
            {"id": privileged_equipment, "office": office},
        )
    period_id = f"priv_{suf}"

    with app_engine.begin() as db:
        for table in expected_tables:
            db.execute(text(f"SELECT * FROM {table} LIMIT 0"))
        # The granted column set is enough for lazy period creation with DB defaults.
        db.execute(
            text("""
                INSERT INTO reading_periods(id, office_id, month, created_at, updated_at)
                VALUES (:id, :office, DATE '2025-01-01', now(), now())
            """),
            {"id": period_id, "office": office},
        )
        db.execute(
            text(
                "UPDATE equipment SET custom = '{\"privilege\": true}'::jsonb, "
                "updated_at = now() WHERE id = :id"
            ),
            {"id": privileged_equipment},
        )
    with admin.connect() as db:
        assert (
            db.scalar(
                text("SELECT custom ->> 'privilege' FROM equipment WHERE id = :id"),
                {"id": privileged_equipment},
            )
            == "true"
        )
        period = (
            db.execute(
                text("""
                    SELECT status, version, closed_at, closed_by FROM reading_periods
                    WHERE id = :id
                """),
                {"id": period_id},
            )
            .mappings()
            .one()
        )
        assert period["status"] == "open"
        assert period["version"] == 1
        assert period["closed_at"] is None
        assert period["closed_by"] is None

    # Explicit closed/version states and every non-granted equipment column are denied.
    denied = (
        (
            """
                INSERT INTO reading_periods(id, office_id, month, status)
                VALUES (:id, :office, DATE '2025-02-01', 'closed')
            """,
            {"id": f"deny_closed_{suf}", "office": office},
        ),
        (
            """
                INSERT INTO reading_periods(id, office_id, month, version)
                VALUES (:id, :office, DATE '2025-03-01', 99)
            """,
            {"id": f"deny_version_{suf}", "office": office},
        ),
        (
            """
                INSERT INTO reading_periods(id, office_id, month, closed_at)
                VALUES (:id, :office, DATE '2025-04-01', now())
            """,
            {"id": f"deny_closed_at_{suf}", "office": office},
        ),
        (
            "UPDATE users SET status = 'blocked' WHERE id = :id",
            {"id": b09_env["u_e"]},
        ),
        (
            "UPDATE users SET password_hash = 'changed' WHERE id = :id",
            {"id": b09_env["u_e"]},
        ),
        (
            """
                INSERT INTO assignments(id, user_id, role, scope_kind, scope_id, status)
                VALUES (:id, :user, 'E', 'branch', :office, 'active')
            """,
            {"id": f"deny_asg_{suf}", "user": b09_env["u_e"], "office": office},
        ),
    )
    for statement, params in denied:
        with app_engine.connect() as db, pytest.raises(ProgrammingError):
            db.execute(text(statement), params)
    with admin.connect() as db:
        row = (
            db.execute(
                text("""
                    SELECT kind, office_id, valid_from, valid_to, custom
                    FROM equipment WHERE id = :id
                """),
                {"id": privileged_equipment},
            )
            .mappings()
            .one()
        )
        assert row["kind"] == "boiler"
        assert row["office_id"] == office
        assert row["valid_from"] == date(2020, 1, 1)
        assert row["valid_to"] is None
        assert row["custom"] == {"privilege": True}
        assert (
            db.scalar(
                text("""
                    SELECT count(*) FROM reading_periods
                    WHERE id IN (:closed, :version, :closed_at)
                """),
                {
                    "closed": f"deny_closed_{suf}",
                    "version": f"deny_version_{suf}",
                    "closed_at": f"deny_closed_at_{suf}",
                },
            )
            == 0
        )

    # Table-level and extra column grants are rejected by the shared runtime policy.
    def regrant_columns(db) -> None:
        db.execute(
            text(
                "GRANT INSERT (id, office_id, month, created_at, updated_at) "
                f"ON TABLE reading_periods TO {quoted(role)}"
            )
        )
        db.execute(
            text(
                "GRANT UPDATE (full_name, position, work_email, normalized_email, "
                f"notifications_enabled, version, updated_at) ON TABLE users TO {quoted(role)}"
            )
        )

    def policy() -> bool:
        with admin.connect() as db:
            return limited_runtime_role(db, role)

    probes = (
        (
            f"GRANT INSERT ON TABLE reading_periods TO {quoted(role)}",
            f"REVOKE INSERT ON TABLE reading_periods FROM {quoted(role)}",
        ),
        (
            f"GRANT UPDATE (kind) ON TABLE equipment TO {quoted(role)}",
            f"REVOKE UPDATE (kind) ON TABLE equipment FROM {quoted(role)}",
        ),
        (
            f"GRANT INSERT (status) ON TABLE reading_periods TO {quoted(role)}",
            f"REVOKE INSERT (status) ON TABLE reading_periods FROM {quoted(role)}",
        ),
        (
            f"GRANT DELETE ON TABLE equipment TO {quoted(role)}",
            f"REVOKE DELETE ON TABLE equipment FROM {quoted(role)}",
        ),
        (
            f"GRANT UPDATE ON TABLE users TO {quoted(role)}",
            f"REVOKE UPDATE ON TABLE users FROM {quoted(role)}",
        ),
        (
            f"GRANT UPDATE (status) ON TABLE users TO {quoted(role)}",
            f"REVOKE UPDATE (status) ON TABLE users FROM {quoted(role)}",
        ),
    )
    for grant_statement, revoke_statement in probes:
        try:
            with admin.begin() as db:
                db.execute(text(grant_statement))
            with admin.connect() as db:
                assert limited_runtime_role(db, role) is False
        finally:
            with admin.begin() as db:
                db.execute(text(revoke_statement))
                regrant_columns(db)
        assert policy() is True
