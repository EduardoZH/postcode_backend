"""PostgreSQL scope filtering and indistinguishable scoped lookup failures."""

from __future__ import annotations

import os

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.access import _contexts, office_scope_predicate, scoped_office_lookup
from scripts.seed_demo import main as seed_demo


def test_demo_seed_upgrades_legacy_region_only_in_demo_database(monkeypatch) -> None:
    primary = make_url(os.environ["MIGRATION_DATABASE_URL"])
    demo = make_url(os.environ["DEMO_MIGRATION_DATABASE_URL"])
    engine = create_engine(demo)
    primary_engine = create_engine(primary)
    try:
        monkeypatch.setenv("DEMO_MODE", "false")
        with pytest.raises(SystemExit, match="DEMO_MODE=true"):
            seed_demo()
        monkeypatch.setenv("DEMO_MODE", "true")
        alias = primary.set(host="localhost" if primary.host != "localhost" else "127.0.0.1")
        with monkeypatch.context() as env:
            env.setenv("DEMO_MIGRATION_DATABASE_URL", alias.render_as_string(hide_password=False))
            with pytest.raises(SystemExit, match="distinct names"):
                seed_demo()
        with primary_engine.connect() as connection:
            primary_count = connection.scalar(text("SELECT count(*) FROM users WHERE synthetic"))
        with engine.begin() as connection:
            original = connection.scalar(
                text("SELECT scope_id FROM assignments WHERE id='a_demo_r'")
            )
            assert original == "77"
            inserted = connection.execute(
                text("""
                    INSERT INTO access_scopes VALUES ('region','Москва','Москва')
                    ON CONFLICT DO NOTHING RETURNING id
                """)
            ).scalar_one_or_none()
            connection.execute(text("UPDATE assignments SET scope_id='Москва' WHERE id='a_demo_r'"))
        try:
            for _ in range(2):
                seed_demo()
                with Session(engine) as db:
                    (context,) = _contexts(db, "demo_r", demo=True)
                    assert context["scope_id"] == "77"
                    assert office_scope_predicate(context)[1] == {"scope_id": 77}
            with primary_engine.connect() as connection:
                assert connection.scalar(text("SELECT count(*) FROM users WHERE synthetic")) == (
                    primary_count
                )
        finally:
            with engine.begin() as connection:
                connection.execute(
                    text("UPDATE assignments SET scope_id=:scope WHERE id='a_demo_r'"),
                    {"scope": original},
                )
                if inserted:
                    connection.execute(
                        text("DELETE FROM access_scopes WHERE kind='region' AND id=:id"),
                        {"id": inserted},
                    )
    finally:
        engine.dispose()
        primary_engine.dispose()


def test_t01_scopes_filter_before_lookup_and_hide_foreign_ids() -> None:
    url = os.getenv("DATABASE_URL")
    admin_url = os.getenv("MIGRATION_DATABASE_URL")
    if not url or not admin_url:
        pytest.fail(
            "DATABASE_URL and MIGRATION_DATABASE_URL are required for PostgreSQL policy integration"
        )
    engine = create_engine(url, pool_pre_ping=True)
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    import secrets

    suffix = secrets.token_hex(5)
    actor_id = f"scope_actor_{suffix}"
    email = f"{actor_id}@example.invalid"
    region_assignment, zone_assignment = f"r_{suffix}", f"z_{suffix}"
    try:
        with admin_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO access_scopes(kind,id,label) "
                    "VALUES ('region','77','Moscow') ON CONFLICT DO NOTHING"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO access_scopes(kind,id,label) "
                    "VALUES ('zone','center','Center') ON CONFLICT DO NOTHING"
                )
            )
            connection.execute(
                text("""INSERT INTO users(id,full_name,work_email,normalized_email,status)
                VALUES (:id,'Synthetic Scope Actor',:email,:email,'active')"""),
                {"id": actor_id, "email": email},
            )
            connection.execute(
                text("""INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,valid_from)
                VALUES (:id,:user,'R','region','77','2020-01-01')"""),
                {"id": region_assignment, "user": actor_id},
            )
            connection.execute(
                text("""INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,valid_from)
                VALUES (:id,:user,'Z','zone','center','2020-01-01')"""),
                {"id": zone_assignment, "user": actor_id},
            )
        with engine.begin() as connection:
            connection.execute(
                text("""CREATE TEMP TABLE offices (
                  office_id text PRIMARY KEY, organization_id text, zone_id text,
                  region_code integer
                ) ON COMMIT DROP""")
            )
            connection.execute(
                text("""INSERT INTO offices(office_id,organization_id,zone_id,region_code) VALUES
                  ('1201','501','center',77),('1202','501','center',77),
                  ('501','501','east',50),('347','other','center',77),
                  ('1203','other','east',77)""")
            )
            db = Session(bind=connection)
            expected = {
                ("E", "branch", "1201"): {"1201"},
                ("M", "organization", "501"): {"1201", "1202", "501"},
                ("Z", "zone", "center"): {"1201", "1202", "347"},
                ("R", "region", "77"): {"1201", "1202", "1203", "347"},
                ("R", "network", "network"): {"1201", "1202", "1203", "347", "501"},
                ("A", "network", "network"): set(),
            }
            try:
                for (role, kind, scope_id), ids in expected.items():
                    context = {"role": role, "scope_kind": kind, "scope_id": scope_id}
                    predicate, params = office_scope_predicate(context)
                    found = set(
                        db.execute(
                            text(f"SELECT o.office_id FROM offices o WHERE {predicate}"), params
                        ).scalars()
                    )
                    assert found == ids
                issued_contexts = {row["role"]: row for row in _contexts(db, actor_id)}
                assert {"R", "Z"} <= issued_contexts.keys()
                for role, expected_ids in (
                    ("R", {"1201", "1202", "1203", "347"}),
                    ("Z", {"1201", "1202", "347"}),
                ):
                    context = issued_contexts[role]
                    predicate, params = office_scope_predicate(context)
                    actual_ids = set(
                        db.execute(
                            text(f"SELECT o.office_id FROM offices o WHERE {predicate}"), params
                        ).scalars()
                    )
                    assert actual_ids == expected_ids
                own = {"role": "E", "scope_kind": "branch", "scope_id": "1201"}
                assert scoped_office_lookup(db, own, "1201")["office_id"] == "1201"
                errors = []
                for target in ("1202", "absent"):
                    with pytest.raises(HTTPException) as exc:
                        scoped_office_lookup(db, own, target)
                    errors.append((exc.value.status_code, exc.value.headers["X-Error-Code"]))
                assert errors == [(404, "NOT_FOUND"), (404, "NOT_FOUND")]
            finally:
                db.close()
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM assignments WHERE id IN (:r, :z)"),
                {"r": region_assignment, "z": zone_assignment},
            )
            connection.execute(text("DELETE FROM users WHERE id=:id"), {"id": actor_id})
        admin_engine.dispose()


def test_substitution_validity_is_inclusive_and_rechecked() -> None:
    url = os.getenv("DATABASE_URL")
    admin_url = os.getenv("MIGRATION_DATABASE_URL")
    if not url or not admin_url:
        pytest.fail(
            "DATABASE_URL and MIGRATION_DATABASE_URL are required for PostgreSQL policy integration"
        )
    engine = create_engine(url, pool_pre_ping=True)
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    import secrets

    suffix = secrets.token_hex(5)
    principal, actor, reassigned = f"p_{suffix}", f"a_{suffix}", f"r_{suffix}"
    assignment, substitution, scope = f"as_{suffix}", f"d_{suffix}", f"sc_{suffix}"
    try:
        with admin_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO access_scopes(kind,id,label) "
                    "VALUES ('organization',:id,'Synthetic')"
                ),
                {"id": scope},
            )
            for user_id, number in ((principal, 1), (actor, 2), (reassigned, 3)):
                email = f"{user_id}@example.invalid"
                connection.execute(
                    text("""INSERT INTO users(id,full_name,work_email,normalized_email,status)
                    VALUES (:id,:name,:email,:email,'active')"""),
                    {"id": user_id, "name": f"Synthetic {number}", "email": email},
                )
            connection.execute(
                text("""INSERT INTO assignments(id,user_id,role,scope_kind,scope_id,valid_from)
                VALUES (:id,:user,'M','organization',:scope,'2020-01-01')"""),
                {"id": assignment, "user": principal, "scope": scope},
            )
            connection.execute(
                text("""INSERT INTO substitutions(id,from_assignment_id,to_user_id,
                principal_user_id,role,scope_kind,scope_id,start_date,end_date)
                VALUES (:id,:assignment,:actor,:principal,'M','organization',:scope,
                CURRENT_DATE,CURRENT_DATE)"""),
                {
                    "id": substitution,
                    "assignment": assignment,
                    "actor": actor,
                    "principal": principal,
                    "scope": scope,
                },
            )
        with Session(engine) as db:
            # start_date and end_date are both inclusive.
            assert f"d:{substitution}" in {c["id"] for c in _contexts(db, actor)}
            with admin_engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE substitutions SET start_date=CURRENT_DATE + 1, "
                        "end_date=CURRENT_DATE + 1 WHERE id=:id"
                    ),
                    {"id": substitution},
                )
            assert f"d:{substitution}" not in {c["id"] for c in _contexts(db, actor)}
            with admin_engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE substitutions SET start_date=CURRENT_DATE - 1, "
                        "end_date=CURRENT_DATE - 1 WHERE id=:id"
                    ),
                    {"id": substitution},
                )
            assert f"d:{substitution}" not in {c["id"] for c in _contexts(db, actor)}
            with admin_engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE substitutions SET start_date=CURRENT_DATE, "
                        "end_date=CURRENT_DATE, "
                        "status='revoked' WHERE id=:id"
                    ),
                    {"id": substitution},
                )
            assert f"d:{substitution}" not in {c["id"] for c in _contexts(db, actor)}
            with admin_engine.begin() as connection:
                connection.execute(
                    text("UPDATE substitutions SET status='active' WHERE id=:id"),
                    {"id": substitution},
                )
                connection.execute(
                    text("UPDATE assignments SET user_id=:user WHERE id=:id"),
                    {"user": reassigned, "id": assignment},
                )
            assert f"d:{substitution}" not in {c["id"] for c in _contexts(db, actor)}
            with admin_engine.begin() as connection:
                connection.execute(
                    text("UPDATE assignments SET user_id=:user WHERE id=:id"),
                    {"user": principal, "id": assignment},
                )
                connection.execute(
                    text("UPDATE users SET status='blocked' WHERE id=:id"), {"id": principal}
                )
            assert f"d:{substitution}" not in {c["id"] for c in _contexts(db, actor)}
        with admin_engine.begin() as connection:
            connection.execute(text("DELETE FROM substitutions WHERE id=:id"), {"id": substitution})
            connection.execute(text("DELETE FROM assignments WHERE id=:id"), {"id": assignment})
            connection.execute(
                text("DELETE FROM users WHERE id IN (:p,:a,:r)"),
                {"p": principal, "a": actor, "r": reassigned},
            )
            connection.execute(
                text("DELETE FROM access_scopes WHERE kind='organization' AND id=:id"),
                {"id": scope},
            )
    finally:
        engine.dispose()
        admin_engine.dispose()
