"""Insert explicitly synthetic B04 personas into the separate demo database."""

from __future__ import annotations

import os

from sqlalchemy import create_engine, text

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
