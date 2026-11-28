"""Insert explicitly synthetic B04/B06 personas and registry fixtures into the demo database."""

from __future__ import annotations

import os

from sqlalchemy import Connection, create_engine, text

from app.db import demo_database_urls, demo_enabled

PERSONAS = (
    ("demo_e", "Синтетический сотрудник ОПС", "E", "branch", "1201", "ОПС 1201"),
    (
        "demo_m",
        "Синтетический руководитель организации",
        "M",
        "organization",
        "501",
        "Организация 501",
    ),
    ("demo_z", "Синтетический технический специалист", "Z", "zone", "347", "Зона 347"),
    ("demo_r", "Синтетический региональный руководитель", "R", "region", "77", "Москва"),
    (
        "demo_a",
        "Синтетический технический администратор",
        "A",
        "network",
        "network",
        "Техническая сеть",
    ),
)

# Synthetic OPS registry for demo (B06 fixtures)
_DEMO_ORG = ("501", "Организация 501")
_DEMO_ZONE = ("347", "Зона 347")

# offices: (office_id, code, name, address, region_code, zone_id, org_id, type_id)
_DEMO_OFFICES = (
    ("1201", "ОПС-1201", "ОПС № 1201", "ул. Ленина, 1", 77, "347", "501", "standard"),
    ("1202", "ОПС-1202", "ОПС № 1202", "ул. Мира, 5", 77, "347", "501", "standard"),
)

# passport: (office_id, passport_id, valid_from, area_m2, floors, ceiling_h, wall, win, heat, hwc)
_DEMO_PASSPORTS = (
    ("1201", "pv_1201_v1", "2023-01-01", "420.00", 2, "3.00", "brick", "double", "central", False),
    ("1202", "pv_1202_v1", "2023-01-01", "380.00", 3, "2.80", "panel", "single", "central", True),
)


def _seed_registry(connection: Connection) -> None:
    """Insert B06 demo region, org, zone, offices and passports."""
    # Region
    connection.execute(
        text(
            "INSERT INTO regions(region_code,name,center_city) "
            "VALUES (77,'Москва','Москва') ON CONFLICT(region_code) DO NOTHING"
        )
    )
    # Organization
    connection.execute(
        text("INSERT INTO organizations(id,name) VALUES (:id,:name) ON CONFLICT(id) DO NOTHING"),
        {"id": _DEMO_ORG[0], "name": _DEMO_ORG[1]},
    )
    # Zone
    connection.execute(
        text("INSERT INTO service_zones(id,name) VALUES (:id,:name) ON CONFLICT(id) DO NOTHING"),
        {"id": _DEMO_ZONE[0], "name": _DEMO_ZONE[1]},
    )
    # Offices
    for office_id, code, name, address, region_code, zone_id, org_id, type_id in _DEMO_OFFICES:
        connection.execute(
            text("""
                INSERT INTO offices(office_id,code,name,address,region_code,zone_id,
                  organization_id,type_id,status,version)
                VALUES (:oid,:code,:name,:address,:region,:zone,:org,:type,'active',1)
                ON CONFLICT(office_id) DO NOTHING
            """),
            {
                "oid": office_id,
                "code": code,
                "name": name,
                "address": address,
                "region": region_code,
                "zone": zone_id,
                "org": org_id,
                "type": type_id,
            },
        )
    # Passports
    for (
        office_id,
        pv_id,
        valid_from,
        area,
        floors,
        ceiling,
        wall,
        win,
        heat,
        hwc,
    ) in _DEMO_PASSPORTS:
        connection.execute(
            text("""
                INSERT INTO passport_versions(id,office_id,valid_from,area_m2,floors,ceiling_h,
                  wall_material,windows_type,heating_type,has_weather_control,
                  attribute_origins,status,version)
                VALUES (:pid,:oid,:vf,:area,:floors,:ceiling,:wall,:win,:heat,:hwc,
                  jsonb_build_object('source','synthetic_demo'),'approved',1)
                ON CONFLICT(office_id,valid_from) DO NOTHING
            """),
            {
                "pid": pv_id,
                "oid": office_id,
                "vf": valid_from,
                "area": area,
                "floors": floors,
                "ceiling": ceiling,
                "wall": wall,
                "win": win,
                "heat": heat,
                "hwc": hwc,
            },
        )


def main() -> None:
    if not demo_enabled():
        raise SystemExit("DEMO_MODE=true is required to seed demo data")
    try:
        primary, demo = demo_database_urls(
            os.getenv("MIGRATION_DATABASE_URL", ""), os.getenv("DEMO_MIGRATION_DATABASE_URL", "")
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    primary_engine = create_engine(primary)
    engine = create_engine(demo)
    try:
        with primary_engine.connect() as connection:
            if connection.scalar(text("SELECT current_database()")) != primary.database:
                raise SystemExit("Unexpected primary database")
        with engine.begin() as connection:
            if connection.scalar(text("SELECT current_database()")) != demo.database:
                raise SystemExit("Unexpected demo database")
            _seed_registry(connection)
            for user_id, name, role, kind, scope_id, label in PERSONAS:
                email = f"{user_id}@example.invalid"
                connection.execute(
                    text(
                        "INSERT INTO access_scopes(kind,id,label) VALUES (:kind,:scope,:label) "
                        "ON CONFLICT(kind,id) DO NOTHING"
                    ),
                    {"kind": kind, "scope": scope_id, "label": label},
                )
                connection.execute(
                    text(
                        "INSERT INTO users(id,full_name,work_email,normalized_email,"
                        "status,synthetic) "
                        "VALUES (:id,:name,:email,:email,'active',true) ON CONFLICT(id) DO NOTHING"
                    ),
                    {"id": user_id, "name": name, "email": email},
                )
                connection.execute(
                    text(
                        "INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,valid_from) "
                        "SELECT :assignment,:id,:role,:kind,:scope,DATE '2020-01-01' "
                        "FROM users WHERE id=:id AND synthetic AND work_email=:email "
                        "ON CONFLICT(id) DO NOTHING"
                    ),
                    {
                        "assignment": f"a_{user_id}",
                        "id": user_id,
                        "email": email,
                        "role": role,
                        "kind": kind,
                        "scope": scope_id,
                    },
                )
            connection.execute(
                text("""
                    INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,valid_from)
                    SELECT 'a_demo_e_zone',id,'Z','zone','347',DATE '2020-01-01'
                    FROM users WHERE id='demo_e' AND synthetic
                      AND work_email='demo_e@example.invalid'
                    ON CONFLICT(id) DO NOTHING
                """)
            )
            connection.execute(
                text("""
                    UPDATE assignments AS a SET scope_id='77'
                    FROM users AS u
                    WHERE a.id='a_demo_r' AND a.user_id=u.id AND u.id='demo_r'
                      AND u.synthetic AND u.work_email='demo_r@example.invalid'
                      AND a.role='R' AND a.scope_kind='region' AND a.scope_id='Москва'
                """)
            )
        print(f"Seeded {len(PERSONAS)} synthetic personas in the configured demo database.")
    finally:
        engine.dispose()
        primary_engine.dispose()


if __name__ == "__main__":
    main()
