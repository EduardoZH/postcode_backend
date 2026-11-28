"""G2-DEMO seed: idempotency, incompatibility rollback, content and period readiness."""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text

from scripts import seed_demo_water_heat as seedmod

OFFICES = ("1201", "1202")


def _demo_snapshot(engine) -> dict:
    with engine.connect() as db:
        return _snapshot_rows(db)


def _snapshot_rows(db) -> dict:
    equipment = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT id, office_id, kind, serial, valid_from, valid_to, version
                FROM equipment WHERE office_id = ANY(:offices) ORDER BY id
            """),
            {"offices": list(OFFICES)},
        ).all()
    ]
    meters = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT meter_id, office_id, resource, unit, serial, installed_at,
                       initial_value, tariff_band
                FROM meters WHERE office_id = ANY(:offices) ORDER BY meter_id
            """),
            {"offices": list(OFFICES)},
        ).all()
    ]
    readings = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT r.id, r.reading_id, r.revision_no, r.meter_id, r.reading_date,
                       r.value, r.source, r.status, r.author_id, r.is_baseline, r.is_final
                FROM readings r JOIN meters m ON m.meter_id = r.meter_id
                WHERE m.office_id = ANY(:offices)
                ORDER BY r.meter_id, r.reading_date, r.revision_no
            """),
            {"offices": list(OFFICES)},
        ).all()
    ]
    tariffs = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT t.id, t.region_code, t.resource, t.price, t.unit, t.valid_from,
                       t.tariff_band, t.reason
                FROM tariffs t
                JOIN dictionary_items d ON d.id = t.resource
                WHERE d.code IN ('water', 'heat') ORDER BY t.region_code, t.resource
            """)
        ).all()
    ]
    users = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT id, status, synthetic FROM users
                WHERE id IN ('demo_e', 'demo_e_1202') ORDER BY id
            """)
        ).all()
    ]
    assignments = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT id, user_id, role, scope_kind, scope_id, status
                FROM assignments WHERE id IN ('a_demo_e', 'a_demo_e_1202')
                ORDER BY id
            """)
        ).all()
    ]
    periods = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT office_id, month, status, version FROM reading_periods
                WHERE office_id = ANY(:offices) ORDER BY office_id, month
            """),
            {"offices": list(OFFICES)},
        ).all()
    ]
    offices = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT office_id, status, version FROM offices
                WHERE office_id = ANY(:offices) ORDER BY office_id
            """),
            {"offices": list(OFFICES)},
        ).all()
    ]
    dictionaries = [
        tuple(row)
        for row in db.execute(
            text("""
                SELECT id, dictionary, code, name, unit, tariff_bands::text, archived
                FROM dictionary_items
                WHERE dictionary = 'resource' AND code IN ('water', 'heat', 'electricity')
                ORDER BY id
            """)
        ).all()
    ]
    return {
        "equipment": equipment,
        "meters": meters,
        "readings": readings,
        "tariffs": tariffs,
        "users": users,
        "assignments": assignments,
        "periods": periods,
        "offices": offices,
        "dictionaries": dictionaries,
    }


def _primary_snapshot(engine) -> tuple:
    with engine.connect() as db:
        return tuple(
            db.execute(text(sql)).scalar()
            for sql in (
                "SELECT count(*) FROM offices",
                "SELECT count(*) FROM equipment",
                "SELECT count(*) FROM meters",
                "SELECT count(*) FROM readings",
                "SELECT count(*) FROM tariffs",
                "SELECT count(*) FROM reading_periods",
                "SELECT md5(COALESCE(string_agg("
                "office_id || ':' || status, ',' ORDER BY office_id), '')) FROM offices",
            )
        )


@pytest.fixture
def g2_demo_engines(monkeypatch):
    for setting in (
        "DATABASE_URL",
        "MIGRATION_DATABASE_URL",
        "DEMO_DATABASE_URL",
        "DEMO_MIGRATION_DATABASE_URL",
    ):
        if not os.environ.get(setting):
            pytest.fail(f"{setting} is required for the G2-DEMO integration test")
    monkeypatch.setenv("DEMO_MODE", "true")
    demo = create_engine(os.environ["DEMO_MIGRATION_DATABASE_URL"], pool_pre_ping=True)
    primary = create_engine(os.environ["MIGRATION_DATABASE_URL"], pool_pre_ping=True)
    with demo.connect() as db:
        offices = db.scalar(
            text("SELECT count(*) FROM offices WHERE office_id = ANY(:offices)"),
            {"offices": list(OFFICES)},
        )
    if offices != len(OFFICES):
        pytest.fail("demo registry is not seeded; run scripts.seed_demo first")
    # The suite starts from at least one successful run of the fixture.
    seedmod.main()
    try:
        yield demo, primary
    finally:
        demo.dispose()
        primary.dispose()


def _meter_ids(engine) -> dict[tuple[str, str], str]:
    with engine.connect() as db:
        return {
            (row["office_id"], row["resource"]): row["meter_id"]
            for row in db.execute(
                text("""
                    SELECT m.office_id, d.code AS resource, m.meter_id
                    FROM meters m
                    JOIN equipment e ON e.id = m.meter_id
                    JOIN dictionary_items d ON d.id = m.resource
                    WHERE m.office_id = ANY(:offices) AND e.valid_to IS NULL
                      AND d.dictionary = 'resource'
                """),
                {"offices": list(OFFICES)},
            ).mappings()
        }


def test_g2_demo_seed_is_idempotent_and_complete(g2_demo_engines) -> None:
    demo, primary = g2_demo_engines
    primary_before = _primary_snapshot(primary)
    before = _demo_snapshot(demo)

    seedmod.main()
    seedmod.main()

    assert _demo_snapshot(demo) == before
    assert _primary_snapshot(primary) == primary_before

    meters = _meter_ids(demo)
    assert len(meters) == 6
    assert {office for office, _ in meters} == set(OFFICES)
    assert {resource for _, resource in meters} == {"water", "heat", "electricity"}

    with demo.connect() as db:
        # One author per demo branch; 1202 gets its own E employee.
        authors = {
            row["office_id"]: row["author"]
            for row in db.execute(
                text("""
                    SELECT m.office_id, min(r.author_id) AS author
                    FROM readings r JOIN meters m ON m.meter_id = r.meter_id
                    WHERE m.office_id = ANY(:offices) AND r.status = 'active'
                    GROUP BY m.office_id
                """),
                {"offices": list(OFFICES)},
            ).mappings()
        }
        assert authors == {"1201": "demo_e", "1202": "demo_e_1202"}

        seeded = {
            (row["office_id"], row["resource"], row["reading_date"]): row
            for row in db.execute(
                text("""
                    SELECT m.office_id, d.code AS resource, r.reading_date, r.value,
                           r.source, r.is_baseline, r.is_final, r.author_id
                    FROM readings r
                    JOIN meters m ON m.meter_id = r.meter_id
                    JOIN dictionary_items d ON d.id = m.resource
                    WHERE m.office_id = ANY(:offices) AND r.status = 'active'
                """),
                {"offices": list(OFFICES)},
            ).mappings()
        }
        for office in OFFICES:
            for resource, values in (
                (
                    "water",
                    (
                        ("100", "2026-09-30", "commission"),
                        ("110", "2026-10-31", "demo"),
                        ("118", "2026-11-25", "demo"),
                    ),
                ),
                (
                    "heat",
                    (
                        ("20", "2026-09-30", "commission"),
                        ("22", "2026-10-31", "demo"),
                        ("25", "2026-11-25", "demo"),
                    ),
                ),
            ):
                for index, (value, day, source) in enumerate(values):
                    row = seeded[(office, resource, date.fromisoformat(day))]
                    assert Decimal(row["value"]) == Decimal(value)
                    assert row["source"] == source
                    assert row["is_baseline"] is (index == 0)
                    assert row["is_final"] is False
            # 1201 keeps an October electricity closing reading; 1202 does not.
            electricity = {
                day: row
                for (office_id, resource, day), row in seeded.items()
                if office_id == office and resource == "electricity"
            }
            if office == "1201":
                assert date(2026, 10, 31) in electricity
                assert electricity[date(2026, 10, 31)]["is_baseline"] is False
            else:
                assert date(2026, 10, 31) not in electricity
                assert date(2026, 10, 15) in electricity

        # Exact derived intervals for the control tariffs.
        expected = {
            "water": (
                (date(2026, 9, 30), Decimal("0"), Decimal("42.50"), Decimal("0.00"), "m3"),
                (date(2026, 10, 31), Decimal("10"), Decimal("42.50"), Decimal("425.00"), "m3"),
                (date(2026, 11, 25), Decimal("8"), Decimal("42.50"), Decimal("340.00"), "m3"),
            ),
            "heat": (
                (date(2026, 9, 30), Decimal("0"), Decimal("2180"), Decimal("0.00"), "Gcal"),
                (date(2026, 10, 31), Decimal("2"), Decimal("2180"), Decimal("4360.00"), "Gcal"),
                (date(2026, 11, 25), Decimal("3"), Decimal("2180"), Decimal("6540.00"), "Gcal"),
            ),
        }
        for office in OFFICES:
            for resource, rows in expected.items():
                actual = [
                    tuple(row)
                    for row in db.execute(
                        text("""
                            SELECT reading_date, consumption, tariff_price, cost_rub, unit
                            FROM v_consumption_intervals WHERE meter_id = :meter
                            ORDER BY reading_date
                        """),
                        {"meter": meters[(office, resource)]},
                    ).all()
                ]
                assert actual == list(rows)

        monthly = {
            (row["office_id"], row["resource"], row["unit"]): row
            for row in db.execute(
                text("""
                    SELECT v.office_id, d.code AS resource, v.unit, v.quantity,
                           v.cost_rub, v.missing_tariff
                    FROM v_monthly_consumption v
                    JOIN dictionary_items d ON d.id = v.resource
                    WHERE v.month = DATE '2026-10-01' AND v.office_id = ANY(:offices)
                """),
                {"offices": list(OFFICES)},
            ).mappings()
        }
        for office in OFFICES:
            assert (office, "water", "m3") in monthly
            assert (office, "heat", "Gcal") in monthly
            assert (office, "electricity", "kWh") in monthly
            assert Decimal(monthly[(office, "water", "m3")]["quantity"]) == Decimal("10")
            assert Decimal(monthly[(office, "water", "m3")]["cost_rub"]) == Decimal("425.00")
            assert Decimal(monthly[(office, "heat", "Gcal")]["quantity"]) == Decimal("2")
            assert Decimal(monthly[(office, "heat", "Gcal")]["cost_rub"]) == Decimal("4360.00")
            assert monthly[(office, "electricity", "kWh")]["unit"] == "kWh"


def test_g2_demo_seed_rejects_incompatible_key(g2_demo_engines) -> None:
    demo, _primary = g2_demo_engines
    before = _demo_snapshot(demo)
    with demo.begin() as db:
        db.execute(text("UPDATE dictionary_items SET unit = 'm3-incompatible' WHERE id = 'water'"))
    try:
        with pytest.raises(SystemExit) as exc:
            seedmod.main()
        message = str(exc.value)
        assert message.startswith("G2-DEMO seed rejected:")
        assert "water" in message
        assert "m3" in message
    finally:
        with demo.begin() as db:
            db.execute(text("UPDATE dictionary_items SET unit = 'm3' WHERE id = 'water'"))
    assert _demo_snapshot(demo) == before


def test_g2_demo_seed_parallel_runs(g2_demo_engines) -> None:
    demo, _primary = g2_demo_engines
    before = _demo_snapshot(demo)
    failures: list[BaseException] = []
    barrier = threading.Barrier(2)

    def run() -> None:
        barrier.wait(timeout=15)
        try:
            seedmod.main()
        except BaseException as exc:  # pragma: no cover - failure path
            failures.append(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        for future in futures:
            future.result(timeout=60)
    assert failures == []
    assert _demo_snapshot(demo) == before


def test_g2_demo_seed_deterministic_ids(g2_demo_engines) -> None:
    demo, _primary = g2_demo_engines
    meters = _meter_ids(demo)
    expected = {
        (office, resource): f"g2demo-{resource}-{office}"
        for office in OFFICES
        for resource in ("water", "heat", "electricity")
    }
    assert meters == expected
    with demo.connect() as db:
        assert (
            db.scalar(
                text("""
                    SELECT count(*) FROM readings
                    WHERE id LIKE 'g2demo-%' AND status = 'active'
                """)
            )
            == 16
        )
        assert db.scalar(text("SELECT count(*) FROM tariffs WHERE id LIKE 'g2demo-tariff-%'")) == 2


def test_g2_demo_seed_does_not_touch_foreign_readings(g2_demo_engines) -> None:
    demo, _primary = g2_demo_engines
    meters = _meter_ids(demo)
    marker = uuid.uuid4().hex[:10]
    with demo.begin() as db:
        db.execute(
            text("""
                INSERT INTO readings(
                  id, reading_id, revision_no, meter_id, reading_date, value, source,
                  status, author_id, is_baseline, is_final)
                VALUES (:id, :logical, 1, :meter, DATE '2026-11-27', 120, 'demo',
                        'active', 'demo_e', false, false)
            """),
            {
                "id": f"manual-{marker}",
                "logical": f"manual-log-{marker}",
                "meter": meters[("1201", "water")],
            },
        )
    try:
        seedmod.main()
        with demo.connect() as db:
            row = db.execute(
                text("SELECT value FROM readings WHERE id = :id"), {"id": f"manual-{marker}"}
            ).one()
        assert Decimal(row[0]) == Decimal("120")
    finally:
        with demo.begin() as db:
            db.execute(text("DELETE FROM readings WHERE id = :id"), {"id": f"manual-{marker}"})


def test_g2_demo_http_periods_scope_roles_and_context(g2_demo_engines, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    demo, _primary = g2_demo_engines
    meters = _meter_ids(demo)
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("CSRF_HMAC_KEY", "synthetic-g2-demo-csrf-key-0123456789")

    with TestClient(create_app()) as client:

        def login(persona: str) -> dict:
            response = client.post("/api/v1/demo/session", json={"persona_id": persona})
            assert response.status_code == 200, response.text
            return response.json()

        # E of 1201: three visible channels, complete October, incomplete November.
        employee = login("demo_e")
        assert employee["menu_keys"] == [
            "my_day",
            "branch",
            "branches",
            "meters",
            "resources",
        ]
        assert employee["capabilities"] == [
            "session.read",
            "GET /branches",
            "GET /equipment",
            "GET /readings",
            "POST /readings",
        ]
        visible = client.get("/api/v1/equipment", params={"branch_id": "1201"})
        assert visible.status_code == 200
        assert {item["id"] for item in visible.json()["items"]} == {
            meters[("1201", "water")],
            meters[("1201", "heat")],
            meters[("1201", "electricity")],
        }
        october = client.get("/api/v1/branches/1201/periods/2026-10")
        assert october.status_code == 200, october.text
        assert october.json()["expected_meters"] == 3
        assert october.json()["missing_meter_ids"] == []
        assert october.json()["can_close"] is True
        journal = client.get("/api/v1/readings", params={"branch_id": "1201", "month": "2026-10"})
        assert journal.status_code == 200, journal.text
        rows = {item["resource_id"]: item for item in journal.json()["items"]}
        assert Decimal(rows["water"]["consumption"]) == Decimal("10")
        assert Decimal(rows["water"]["cost_rub"]) == Decimal("425.00")
        assert Decimal(rows["heat"]["consumption"]) == Decimal("2")
        assert Decimal(rows["heat"]["cost_rub"]) == Decimal("4360.00")
        assert rows["water"]["author"]["id"] == "demo_e"
        november = client.get("/api/v1/branches/1201/periods/2026-11").json()
        assert november["expected_meters"] == 3
        assert set(november["missing_meter_ids"]) == {
            meters[("1201", "water")],
            meters[("1201", "heat")],
            meters[("1201", "electricity")],
        }
        assert november["can_close"] is False
        assert "MONTH_NOT_FINISHED" in november["blocking_reasons"]

        # Foreign ids and branches stay 404 for E of 1201.
        assert client.get(f"/api/v1/equipment/{meters[('1202', 'water')]}").status_code == 404
        reading_1202 = client.get(
            "/api/v1/readings", params={"branch_id": "1202", "month": "2026-10"}
        )
        assert reading_1202.status_code == 404

        # E of 1202 sees its own three channels and the preserved electricity gap.
        employee_1202 = login("demo_e_1202")
        assert employee_1202["active_context"]["scope"]["id"] == "1202"
        assert employee_1202["menu_keys"] == employee["menu_keys"]
        assert employee_1202["capabilities"] == employee["capabilities"]
        october_1202 = client.get("/api/v1/branches/1202/periods/2026-10").json()
        assert october_1202["expected_meters"] == 3
        assert october_1202["missing_meter_ids"] == [meters[("1202", "electricity")]]
        assert october_1202["can_close"] is False
        assert client.get(f"/api/v1/equipment/{meters[('1201', 'water')]}").status_code == 404
        own_journal = client.get(
            "/api/v1/readings", params={"branch_id": "1202", "month": "2026-10"}
        ).json()["items"]
        assert {item["author"]["id"] for item in own_journal} == {"demo_e_1202"}
        foreign_reading = own_journal[0]["id"]
        login("demo_e")
        assert client.get(f"/api/v1/readings/{foreign_reading}").status_code == 404

        # Registry, technician and regional managers keep the reading/meters metadata.
        for persona, role_extra in (
            ("demo_m", None),
            ("demo_z", "POST /equipment"),
            ("demo_r", None),
        ):
            session = login(persona)
            assert "meters" in session["menu_keys"] and "resources" in session["menu_keys"]
            for capability in ("GET /branches", "GET /equipment", "GET /readings"):
                assert capability in session["capabilities"]
            assert "POST /readings" not in session["capabilities"]
            if role_extra is None:
                assert "POST /equipment" not in session["capabilities"]
            else:
                assert role_extra in session["capabilities"]
            equipment = client.get("/api/v1/equipment")
            assert equipment.status_code == 200
            assert len(equipment.json()["items"]) >= 6

        # A keeps catalogues only: no business journal, no equipment command.
        administrator = login("demo_a")
        assert administrator["menu_keys"] == ["my_day", "settings", "dirs"]
        assert administrator["capabilities"] == ["session.read", "GET /directories"]
        assert "POST /equipment" not in administrator["capabilities"]
        assert client.get("/api/v1/directories").status_code == 200
        resources = client.get("/api/v1/directories/resource/entries")
        assert resources.status_code == 200
        assert {"water", "heat"} <= {item["id"] for item in resources.json()["items"]}
        assert client.get("/api/v1/equipment").json()["items"] == []
        denied = client.post(
            "/api/v1/equipment",
            json={
                "branch_id": "1201",
                "kind_id": "meter",
                "serial": "A-NOT-ALLOWED",
                "valid_from": "2026-11-26",
                "next_service_date": "2027-11-26",
                "reason": "A must not create equipment",
            },
            headers={
                "X-CSRF-Token": administrator["csrf_token"],
                "Idempotency-Key": str(uuid.uuid4()),
            },
        )
        assert denied.status_code == 403

        # Context switch E -> Z -> E refreshes menus, capabilities and scope.
        employee = login("demo_e")
        zone = client.put(
            "/api/v1/session/context",
            json={"context_id": "a:a_demo_e_zone"},
            headers={"X-CSRF-Token": employee["csrf_token"]},
        )
        assert zone.status_code == 200, zone.text
        assert zone.json()["menu_keys"] == [
            "my_day",
            "zone",
            "branches",
            "meters",
            "resources",
        ]
        assert set(zone.json()["capabilities"]) == {
            "session.read",
            "GET /branches",
            "GET /equipment",
            "GET /readings",
            "POST /equipment",
        }
        zone_equipment = client.get("/api/v1/equipment")
        assert len(zone_equipment.json()["items"]) >= 6
        back = client.put(
            "/api/v1/session/context",
            json={"context_id": "a:a_demo_e"},
            headers={"X-CSRF-Token": zone.json()["csrf_token"]},
        )
        assert back.status_code == 200, back.text
        assert back.json()["capabilities"][-1] == "POST /readings"
        back_equipment = client.get("/api/v1/equipment")
        assert {item["branch_id"] for item in back_equipment.json()["items"]} == {"1201"}
        # The token from the switched session is current for a command preview.
        preview = client.post(
            "/api/v1/readings/validate",
            json={
                "branch_id": "1201",
                "meter_id": meters[("1201", "water")],
                "reading_date": "2026-11-26",
                "value": "119",
                "purpose": "manual",
            },
            headers={"X-CSRF-Token": back.json()["csrf_token"]},
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["valid"] is True
        assert preview.json()["expected_cost_rub"] == "42.50"
        assert preview.json()["previous_value"] == "118"
        manual = client.post(
            "/api/v1/readings",
            json={
                "branch_id": "1201",
                "meter_id": meters[("1201", "water")],
                "reading_date": "2026-11-26",
                "value": "119",
            },
            headers={
                "X-CSRF-Token": back.json()["csrf_token"],
                "Idempotency-Key": str(uuid.uuid4()),
            },
        )
        assert manual.status_code == 201, manual.text
        reading_id = manual.json()["id"]
        try:
            before_repeat = _demo_snapshot(demo)
            seedmod.main()
            assert _demo_snapshot(demo) == before_repeat
        finally:
            with demo.begin() as db:
                db.execute(text("DELETE FROM readings WHERE id = :id"), {"id": reading_id})


def test_g2_demo_seed_requires_demo_mode(monkeypatch) -> None:
    monkeypatch.setenv("DEMO_MODE", "false")
    with pytest.raises(SystemExit) as exc:
        seedmod.main()
    assert "DEMO_MODE" in str(exc.value)


def test_g2_demo_seed_requires_distinct_databases(g2_demo_engines, monkeypatch) -> None:
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("DEMO_MIGRATION_DATABASE_URL", os.environ["MIGRATION_DATABASE_URL"])
    with pytest.raises(SystemExit) as exc:
        seedmod.main()
    assert "distinct" in str(exc.value).lower()


@pytest.fixture
def demo_transaction(g2_demo_engines):
    demo, _primary = g2_demo_engines
    with demo.connect() as db, db.begin() as transaction:
        yield db
        transaction.rollback()


def test_g2_demo_seed_rejects_expired_employee_assignment(demo_transaction):
    db = demo_transaction
    db.execute(
        text("""
            UPDATE assignments SET valid_until = DATE '2026-11-25'
            WHERE id = 'a_demo_e_1202'
        """)
    )
    with (
        pytest.raises(seedmod.SeedError, match="no valid E assignment for branch 1202"),
        db.begin_nested(),
    ):
        seedmod.seed(db)


def _remove_demo_channels(db, *, condition):
    params = {"pattern": condition}
    db.execute(text("DELETE FROM readings WHERE meter_id LIKE :pattern"), params)
    db.execute(text("DELETE FROM meters WHERE meter_id LIKE :pattern"), params)
    db.execute(text("DELETE FROM equipment WHERE id LIKE :pattern"), params)


def _existing_water(db, installed, neighbor=None, *, unit="m3"):
    _remove_demo_channels(db, condition="g2demo-water-1201")
    db.execute(
        text("""
        UPDATE dictionary_items SET tariff_bands = tariff_bands || '["Дневной"]'::jsonb
        WHERE id = 'water'
    """)
    )
    params = {"installed": installed, "unit": unit}
    db.execute(
        text("""
        INSERT INTO equipment(id, office_id, kind, serial, valid_from, next_service_date)
        VALUES ('existing-water', '1201', 'meter', 'EXISTING-1201', :installed, DATE '2027-09-01')
    """),
        params,
    )
    db.execute(
        text("""
        INSERT INTO meters (
            meter_id, office_id, resource, unit, serial, installed_at, initial_value, tariff_band
        )
        VALUES (
            'existing-water', '1201', 'water', :unit, 'EXISTING-1201', :installed, 200, 'Дневной'
        )
    """),
        params,
    )
    db.execute(
        text("""
        INSERT INTO readings(
            id, reading_id, revision_no, meter_id, reading_date, value, source,
            author_id, is_baseline
        )
        VALUES ('original-opening', 'original-opening-log', 1, 'existing-water',
                :installed, 200, 'commission', 'demo_e', true)
    """),
        params,
    )
    if neighbor is not None:
        day, value = neighbor
        db.execute(
            text("""
            INSERT INTO readings(
                id, reading_id, revision_no, meter_id, reading_date, value, source, author_id
            )
            VALUES ('original-manual', 'original-manual-log', 1, 'existing-water',
                    :day, :value, 'manual', 'demo_e')
        """),
            {"day": day, "value": value},
        )


@pytest.mark.parametrize("installed", [date(2026, 10, 1), date(2026, 9, 30)])
def test_g2_demo_seed_preserves_existing_water_commissioning(demo_transaction, installed):
    db = demo_transaction
    _existing_water(db, installed, neighbor=(date(2026, 11, 5), 215))
    before = _snapshot_rows(db)

    seedmod.seed(db)

    after = _snapshot_rows(db)
    assert after["equipment"] == before["equipment"]
    assert after["meters"] == before["meters"]
    assert all(row in after["readings"] for row in before["readings"])
    assert db.execute(
        text("""
        SELECT reading_date, value, is_baseline FROM readings
        WHERE meter_id = 'existing-water' AND status = 'active' ORDER BY reading_date
    """)
    ).all() == [
        (installed, Decimal("200"), True),
        (date(2026, 10, 31), Decimal("210"), False),
        (date(2026, 11, 5), Decimal("215"), False),
        (date(2026, 11, 25), Decimal("218"), False),
    ]
    assert db.execute(
        text("""
        SELECT consumption, tariff_price, unit FROM v_consumption_intervals
        WHERE meter_id = 'existing-water' AND reading_date = DATE '2026-10-31'
    """)
    ).one() == (Decimal("10"), Decimal("42.50"), "m3")

    seedmod.seed(db)
    assert _snapshot_rows(db) == after


@pytest.mark.parametrize(
    ("installed", "neighbor", "unit", "reason"),
    [
        (date(2026, 9, 30), (date(2026, 10, 20), 211), "m3", "conflicts with adjacent"),
        (date(2026, 9, 30), (date(2026, 11, 5), 209), "m3", "conflicts with adjacent"),
        (date(2026, 9, 30), None, "Gcal", "expected 'm3'"),
        (date(2026, 11, 1), None, "m3", "not installed or active on 2026-10-31"),
    ],
)
def test_g2_demo_seed_rejects_incompatible_existing_water(
    demo_transaction, installed, neighbor, unit, reason
):
    db = demo_transaction
    _existing_water(db, installed, neighbor, unit=unit)
    before = _snapshot_rows(db)

    with (
        pytest.raises(seedmod.SeedError, match=f"branch 1201, meter 'existing-water'.*{reason}"),
        db.begin_nested(),
    ):
        seedmod.seed(db)

    assert _snapshot_rows(db) == before


def test_g2_demo_seed_fills_closed_office_and_preserves_history(demo_transaction):
    db = demo_transaction
    _remove_demo_channels(db, condition="g2demo-%-1202")
    db.execute(text("UPDATE offices SET status = 'closed' WHERE office_id = '1202'"))
    before = _snapshot_rows(db)

    seedmod.seed(db)
    after = _snapshot_rows(db)
    assert after["offices"] == before["offices"]
    assert after["periods"] == before["periods"]
    assert len(after["meters"]) - len(before["meters"]) == 3
    assert len(after["readings"]) - len(before["readings"]) == 8

    db.execute(
        text("""
        INSERT INTO reading_periods(id, office_id, month, status)
        VALUES ('g2-r1-closed-oct', '1202', DATE '2026-10-01', 'closed')
        ON CONFLICT (office_id, month) DO UPDATE SET status = 'closed'
    """)
    )
    after_close = _snapshot_rows(db)
    seedmod.seed(db)
    assert _snapshot_rows(db) == after_close


def test_g2_demo_seed_rolls_back_when_closed_office_has_incomplete_closed_month(demo_transaction):
    db = demo_transaction
    _remove_demo_channels(db, condition="g2demo-%")
    db.execute(text("DELETE FROM tariffs WHERE id LIKE 'g2demo-tariff-%'"))
    db.execute(text("DELETE FROM dictionary_items WHERE id IN ('water', 'heat', 'meter')"))
    db.execute(text("UPDATE offices SET status = 'closed' WHERE office_id = '1202'"))
    db.execute(
        text("""
        INSERT INTO reading_periods(id, office_id, month, status)
        VALUES ('g2-r1-closed-oct', '1202', DATE '2026-10-01', 'closed')
        ON CONFLICT (office_id, month) DO UPDATE SET status = 'closed'
    """)
    )
    before = _snapshot_rows(db)

    with (
        pytest.raises(seedmod.SeedError, match=r"branch 1202.*period 2026-10 is closed"),
        db.begin_nested(),
    ):
        seedmod.seed(db)

    assert _snapshot_rows(db) == before
    assert db.scalar(text("SELECT count(*) FROM dictionary_items WHERE id = 'meter'")) == 0


def test_g2_demo_seed_leaves_following_closed_interval_untouched(demo_transaction):
    db = demo_transaction
    db.execute(text("DELETE FROM readings WHERE id = 'g2demo-water-1202-20261031'"))
    db.execute(text("UPDATE offices SET status = 'closed' WHERE office_id = '1202'"))
    db.execute(
        text("""
        INSERT INTO reading_periods(id, office_id, month, status)
        VALUES ('g2-r1-closed-nov', '1202', DATE '2026-11-01', 'closed')
        ON CONFLICT (office_id, month) DO UPDATE SET status = 'closed'
    """)
    )
    before = _snapshot_rows(db)

    with (
        pytest.raises(seedmod.SeedError, match=r"branch 1202.*period 2026-11 is closed"),
        db.begin_nested(),
    ):
        seedmod.seed(db)

    assert _snapshot_rows(db) == before


def test_g2_demo_closed_office_history_stays_read_only(g2_demo_engines, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    demo, _primary = g2_demo_engines
    monkeypatch.setenv("CSRF_HMAC_KEY", "synthetic-g2-demo-csrf-key-0123456789")
    with demo.begin() as db:
        original = db.scalar(
            text("""
            SELECT status FROM offices WHERE office_id = '1202' FOR UPDATE
        """)
        )
        db.execute(text("UPDATE offices SET status = 'closed' WHERE office_id = '1202'"))

    try:
        before = _demo_snapshot(demo)
        seedmod.main()
        assert _demo_snapshot(demo) == before
        with TestClient(create_app()) as client:
            session = client.post("/api/v1/demo/session", json={"persona_id": "demo_e_1202"})
            assert session.status_code == 200, session.text
            journal = client.get(
                "/api/v1/readings", params={"branch_id": "1202", "month": "2026-10"}
            )
            assert journal.status_code == 200, journal.text
            assert len(journal.json()["items"]) == 3
            assert all(row["allowed_actions"] == [] for row in journal.json()["items"])
            rejected = client.post(
                "/api/v1/readings",
                json={
                    "branch_id": "1202",
                    "meter_id": "g2demo-water-1202",
                    "reading_date": "2026-11-26",
                    "value": "119",
                },
                headers={
                    "X-CSRF-Token": session.json()["csrf_token"],
                    "Idempotency-Key": str(uuid.uuid4()),
                },
            )
            assert rejected.status_code == 409, rejected.text
            assert "BRANCH_INACTIVE" in rejected.text
            foreign = client.get("/api/v1/equipment/g2demo-water-1201")
            assert foreign.status_code == 404
            zone = client.post("/api/v1/demo/session", json={"persona_id": "demo_z"})
            assert zone.status_code == 200, zone.text
            meter = client.get("/api/v1/equipment/g2demo-water-1202")
            assert meter.status_code == 200, meter.text
            assert meter.json()["allowed_actions"] == []
    finally:
        with demo.begin() as db:
            db.execute(
                text("UPDATE offices SET status = :status WHERE office_id = '1202'"),
                {"status": original},
            )


def test_g2_demo_seed_waits_for_office_command_lock(g2_demo_engines):
    from sqlalchemy.exc import OperationalError

    demo, _primary = g2_demo_engines
    with demo.begin() as command:
        command.execute(text("SELECT 1 FROM offices WHERE office_id = '1202' FOR UPDATE"))
        with pytest.raises(OperationalError) as blocked, demo.begin() as seed_db:
            seed_db.execute(text("SET LOCAL lock_timeout = '250ms'"))
            seedmod.seed(seed_db)
        assert blocked.value.orig.sqlstate == "55P03"
