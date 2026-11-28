"""B05 transaction and concurrency behavior against a local PostgreSQL database."""

from __future__ import annotations

import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.commands import (
    CommandResponse,
    SecretResponse,
    append_audit,
    claim_job,
    enqueue_job,
    execute_idempotently,
    fingerprint,
    finish_job,
    lock_absent_value,
    lock_versioned,
)
from app.worker import process_one_job


@pytest.fixture
def databases():
    app_url = os.environ.get("DATABASE_URL")
    admin_url = os.environ.get("MIGRATION_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.fail("DATABASE_URL and MIGRATION_DATABASE_URL are required")
    app_engine, admin_engine = create_engine(app_url), create_engine(admin_url)
    suffix = uuid.uuid4().hex[:12]
    actor = f"b05_{suffix}"
    peer = f"b05peer_{suffix}"
    context = f"ctx_{suffix}"
    with admin_engine.begin() as db:
        db.execute(
            text("""INSERT INTO users(id,full_name,work_email,normalized_email,status)
          VALUES (:id,'Synthetic B05 Actor',:mail,:mail,'active')"""),
            {"id": actor, "mail": f"{actor}@example.invalid"},
        )
        db.execute(
            text("""INSERT INTO users(id,full_name,work_email,normalized_email,status)
              VALUES (:id,'Synthetic B05 Peer',:mail,:mail,'active')"""),
            {"id": peer, "mail": f"{peer}@example.invalid"},
        )
        db.execute(text(f"CREATE TABLE b05_parent_{suffix} (id text PRIMARY KEY)"))
        db.execute(
            text(f"""CREATE TABLE b05_value_{suffix} (
          id text PRIMARY KEY, parent_id text NOT NULL,
          version integer NOT NULL, value text NOT NULL)""")
        )
        role = app_engine.url.username
        quoted = admin_engine.dialect.identifier_preparer.quote_identifier(role)
        db.execute(
            text(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON b05_parent_{suffix}, b05_value_{suffix} "
                f"TO {quoted}"
            )
        )
        db.execute(text(f"GRANT USAGE ON SCHEMA public TO {quoted}"))
        parent = f"parent_{suffix}"
        db.execute(text(f"INSERT INTO b05_parent_{suffix}(id) VALUES (:id)"), {"id": parent})
    try:
        yield app_engine, admin_engine, suffix, actor, context, parent, peer
    finally:
        with admin_engine.begin() as db:
            # The production ledger is intentionally immutable. Temporarily disable its
            # trigger only in this disposable test database to remove synthetic fixtures.
            db.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
            db.execute(
                text("DELETE FROM audit_events WHERE actor_id IN (:actor,:peer)"),
                {"actor": actor, "peer": peer},
            )
            db.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))
            db.execute(
                text("DELETE FROM idempotency_records WHERE actor_id IN (:actor,:peer)"),
                {"actor": actor, "peer": peer},
            )
            db.execute(
                text("DELETE FROM background_jobs WHERE effect_key LIKE :prefix"),
                {"prefix": f"b05:{suffix}:%"},
            )
            db.execute(
                text("DELETE FROM users WHERE id IN (:actor,:peer)"), {"actor": actor, "peer": peer}
            )
            db.execute(text(f"DROP TABLE b05_value_{suffix}, b05_parent_{suffix}"))
        app_engine.dispose()
        admin_engine.dispose()


def test_version_race_and_first_put_are_serialized(databases) -> None:
    engine, _, suffix, actor, context, parent, _ = databases
    values = f"b05_value_{suffix}"
    barrier = threading.Barrier(2)

    def update_value(new_value: str) -> int:
        with Session(engine) as db, db.begin():
            barrier.wait(timeout=5)
            result = execute_idempotently(
                db,
                actor_id=actor,
                context_id=context,
                key=uuid.uuid4(),
                request_fingerprint=fingerprint(
                    "PUT", f"/test/{suffix}/existing", {"value": new_value}
                ),
                authorize=lambda _: None,
                command=lambda: update_locked_value(db, new_value),
            )
            return result.status

    def update_locked_value(db: Session, new_value: str) -> CommandResponse:
        lock_versioned(
            db,
            lock_sql=f"SELECT id,version,value FROM {values} WHERE id='existing' FOR UPDATE",
            params={},
            expected_version=1,
            authorize=lambda _: None,
        )
        db.execute(
            text(f"UPDATE {values} SET value=:value,version=version+1 WHERE id='existing'"),
            {"value": new_value},
        )
        return CommandResponse(200, {"version": 2}, {"ETag": '"2"'}, {"version": 2})

    with engine.begin() as db:
        db.execute(
            text(f"INSERT INTO {values} VALUES ('existing',:parent,1,'old')"), {"parent": parent}
        )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(update_value, value) for value in ("a", "b")]
        results = []
        for future in futures:
            try:
                results.append(future.result(timeout=10))
            except HTTPException as exc:
                results.append(exc.status_code)
    assert sorted(results) == [200, 412]

    barrier = threading.Barrier(2)

    def first_put(value: str) -> int:
        with Session(engine) as db, db.begin():
            barrier.wait(timeout=5)
            response = execute_idempotently(
                db,
                actor_id=actor,
                context_id=context,
                key=uuid.uuid4(),
                request_fingerprint=fingerprint("PUT", f"/test/{suffix}/first", {"value": value}),
                authorize=lambda _: None,
                command=lambda: put_if_absent(db, value),
            )
            return response.status

    def put_if_absent(db: Session, value: str) -> CommandResponse:
        lock_absent_value(
            db,
            parent_lock_sql=f"SELECT id FROM b05_parent_{suffix} WHERE id=:parent FOR UPDATE",
            params={"parent": parent},
            exists_sql=f"SELECT 1 FROM {values} WHERE id='first'",
            authorize=lambda _: None,
        )
        db.execute(
            text(f"INSERT INTO {values} VALUES ('first',:parent,1,:value)"),
            {"parent": parent, "value": value},
        )
        return CommandResponse(201, {"id": "first"}, {"ETag": '"1"'}, {"id": "first"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(first_put, value) for value in ("a", "b")]
        results = []
        for future in futures:
            try:
                results.append(future.result(timeout=10))
            except HTTPException as exc:
                results.append(exc.status_code)
    assert sorted(results) == [201, 412]


def test_idempotency_audit_jobs_atomic_replay_and_lease(databases) -> None:
    engine, admin, suffix, actor, context, _, peer = databases
    key = uuid.uuid4()
    digest = fingerprint("POST", f"/test/{suffix}", {"value": 1})
    calls = 0
    call_lock = threading.Lock()
    start = threading.Barrier(2)
    scheduled_at = datetime.now(UTC) + timedelta(hours=1)

    # The callable and its audit/job writes share the transaction holding the key.
    def run_once() -> CommandResponse:
        nonlocal calls
        with Session(engine) as db, db.begin():
            start.wait(timeout=5)

            def unit() -> CommandResponse:
                nonlocal calls
                with call_lock:
                    calls += 1
                time.sleep(0.05)
                first_job = enqueue_job(
                    db, kind="synthetic", payload={"safe": True}, effect_key=f"b05:{suffix}:effect"
                )
                second_job = enqueue_job(
                    db,
                    kind="synthetic",
                    payload={"different": True},
                    effect_key=f"b05:{suffix}:effect",
                )
                assert first_job == second_job
                enqueue_job(
                    db,
                    kind="deferred",
                    payload={"safe": True},
                    effect_key=f"b05:{suffix}:deferred",
                    run_after=scheduled_at,
                )
                append_audit(
                    db,
                    actor_id=actor,
                    principal_id=peer,
                    delegation_id=f"delegation_{suffix}",
                    context_id=context,
                    request_id="req-b05",
                    entity_type="test",
                    entity_id=suffix,
                    reason="test",
                    after={"value": 1, "api_token": "synthetic-secret"},
                )
                return CommandResponse(
                    201,
                    {"id": suffix},
                    {"ETag": '"1"', "Set-Cookie": "not-retained"},
                    {"id": suffix, "api_token": "synthetic-secret", "token_count": 2},
                )

            return execute_idempotently(
                db,
                actor_id=actor,
                context_id=context,
                key=key,
                request_fingerprint=digest,
                authorize=lambda _: None,
                command=unit,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(run_once) for _ in range(2)]
        responses = [outcome.result(timeout=10) for outcome in outcomes]
    assert all(response.status == 201 and response.body == {"id": suffix} for response in responses)
    assert all(response.headers == {"ETag": '"1"'} for response in responses)
    assert calls == 1
    with admin.connect() as db:
        saved = db.scalar(
            text(
                "SELECT response_body FROM idempotency_records "
                "WHERE actor_id=:actor AND idempotency_key=:key"
            ),
            {"actor": actor, "key": key},
        )
        audit_row = db.execute(
            text(
                "SELECT after_state::text,principal_id,delegation_id "
                "FROM audit_events WHERE actor_id=:actor"
            ),
            {"actor": actor},
        ).one()
        audit, principal, delegation = audit_row
        assert saved == {"id": suffix}
        assert "synthetic-secret" not in audit
        assert principal == peer and delegation == f"delegation_{suffix}"
        assert (
            db.scalar(
                text("SELECT count(*) FROM audit_events WHERE actor_id=:actor"), {"actor": actor}
            )
            == 1
        )
    with Session(engine) as db, db.begin():
        replay = execute_idempotently(
            db,
            actor_id=actor,
            context_id=context,
            key=key,
            request_fingerprint=digest,
            authorize=lambda _: None,
            command=lambda: pytest.fail("replay ran command"),
        )
        assert replay.status == 201 and replay.body == {"id": suffix}
    with Session(engine) as db, db.begin():
        with pytest.raises(HTTPException) as mismatch:
            execute_idempotently(
                db,
                actor_id=actor,
                context_id=context,
                key=key,
                request_fingerprint=fingerprint("POST", "/different-path", {}),
                authorize=lambda _: None,
                command=lambda: pytest.fail("conflicting request ran"),
            )
        assert mismatch.value.status_code == 409
    with Session(engine) as db, db.begin():
        with pytest.raises(HTTPException) as revoked:
            execute_idempotently(
                db,
                actor_id=actor,
                context_id=context,
                key=key,
                request_fingerprint=digest,
                authorize=lambda _: (_ for _ in ()).throw(
                    HTTPException(403, headers={"X-Error-Code": "FORBIDDEN"})
                ),
                command=lambda: pytest.fail("revoked replay ran"),
            )
        assert revoked.value.status_code == 403

    for isolated_actor, isolated_context in (
        (actor, f"{context}-other"),
        (peer, context),
    ):
        with Session(engine) as db, db.begin():
            independent = execute_idempotently(
                db,
                actor_id=isolated_actor,
                context_id=isolated_context,
                key=key,
                request_fingerprint=digest,
                authorize=lambda _: None,
                command=lambda: CommandResponse(
                    201, {"independent": True}, {}, {"independent": True}
                ),
            )
            assert independent.body == {"independent": True}

    secret_key = uuid.uuid4()
    with Session(engine) as db, db.begin():
        first = execute_idempotently(
            db,
            actor_id=actor,
            context_id=context,
            key=secret_key,
            request_fingerprint=fingerprint("POST", "/secret", {}),
            authorize=lambda _: None,
            command=lambda: SecretResponse(
                201, {"id": suffix, "secret": "shown-once"}, {"id": suffix}, {}
            ),
        )
        assert first.status == 201 and first.body["secret"] == "shown-once"
    with Session(engine) as db, db.begin():
        replay = execute_idempotently(
            db,
            actor_id=actor,
            context_id=context,
            key=secret_key,
            request_fingerprint=fingerprint("POST", "/secret", {}),
            authorize=lambda _: None,
            command=lambda: pytest.fail("secret replay ran command"),
        )
        assert replay.status == 200 and replay.body == {
            "id": suffix,
            "code": "SECRET_ALREADY_SHOWN",
        }
    with admin.connect() as db:
        stored_secret_response = db.scalar(
            text(
                "SELECT response_body::text FROM idempotency_records "
                "WHERE actor_id=:actor AND idempotency_key=:key"
            ),
            {"actor": actor, "key": secret_key},
        )
        assert "shown-once" not in stored_secret_response

    # Same effect key is deduplicated. Lease ownership changes on reclaim and fences old worker.
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)

    claim_barrier = threading.Barrier(2)

    def claim(owner: uuid.UUID):
        with Session(engine) as db, db.begin():
            claim_barrier.wait(timeout=5)
            return claim_job(db, owner=owner, lease_for=timedelta(seconds=1), now=now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [pool.submit(claim, owner) for owner in (owner_a, owner_b)]
        leases = [future.result(timeout=10) for future in claims]
    job_a = next(lease for lease in leases if lease is not None)
    assert sum(lease is not None for lease in leases) == 1
    with Session(engine) as db, db.begin():
        assert claim_job(db, owner=uuid.uuid4(), now=now + timedelta(milliseconds=500)) is None
    with Session(engine) as db, db.begin():
        job_b = claim_job(db, owner=owner_b, now=now + timedelta(seconds=2))
        assert job_b is not None and job_b.id == job_a.id
        assert not finish_job(db, job_a, result={"done": True}, now=now + timedelta(seconds=2))
        assert finish_job(db, job_b, result={"done": True}, now=now + timedelta(seconds=2))
    with Session(engine) as db, db.begin():
        assert claim_job(db, owner=uuid.uuid4(), now=now + timedelta(seconds=2)) is None
    with Session(engine) as db, db.begin():
        deferred = claim_job(db, owner=uuid.uuid4(), now=now + timedelta(hours=2))
        assert deferred is not None and deferred.kind == "deferred"


def test_transaction_rollback_and_audit_immutability(databases) -> None:
    engine, admin, suffix, actor, context, _, _ = databases
    key = uuid.uuid4()
    digest = fingerprint("POST", f"/rollback/{suffix}", {})
    with pytest.raises(RuntimeError, match="injected"), Session(engine) as db, db.begin():
        execute_idempotently(
            db,
            actor_id=actor,
            context_id=context,
            key=key,
            request_fingerprint=digest,
            authorize=lambda _: None,
            command=lambda: CommandResponse(201, {"ok": True}, {}, {"ok": True}),
        )
        append_audit(
            db,
            actor_id=actor,
            principal_id=actor,
            delegation_id=None,
            context_id=context,
            request_id="req",
            entity_type="test",
            entity_id=suffix,
            reason="rollback",
        )
        enqueue_job(db, kind="test", payload={}, effect_key=f"b05:{suffix}:rollback")
        raise RuntimeError("injected")
    with admin.connect() as db:
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM idempotency_records "
                    "WHERE actor_id=:a AND idempotency_key=:k"
                ),
                {"a": actor, "k": key},
            )
            == 0
        )
        assert (
            db.scalar(text("SELECT count(*) FROM audit_events WHERE actor_id=:a"), {"a": actor})
            == 0
        )
        assert (
            db.scalar(
                text("SELECT count(*) FROM background_jobs WHERE effect_key=:k"),
                {"k": f"b05:{suffix}:rollback"},
            )
            == 0
        )

    with engine.begin() as db:
        append_audit(
            db,
            actor_id=actor,
            principal_id=actor,
            delegation_id=None,
            context_id=context,
            request_id="req",
            entity_type="test",
            entity_id=suffix,
            reason="immutable",
        )
    for sql in (
        "UPDATE audit_events SET reason='changed' WHERE actor_id=:a",
        "DELETE FROM audit_events WHERE actor_id=:a",
        "TRUNCATE audit_events",
    ):
        with pytest.raises(DBAPIError), engine.begin() as db:
            db.execute(text(sql), {"a": actor} if ":a" in sql else {})


def test_worker_commits_lease_before_handler_and_retries_neutrally(databases) -> None:
    engine, admin, suffix, _, _, _, _ = databases
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with Session(engine) as db, db.begin():
        enqueue_job(
            db,
            kind="inspect",
            payload={"synthetic": True},
            effect_key=f"b05:{suffix}:worker-success",
        )

    def handler(lease):
        with Session(engine) as db:
            status, owner = db.execute(
                text("SELECT status,lease_owner FROM background_jobs WHERE id=:id"),
                {"id": lease.id},
            ).one()
            assert status == "running" and owner == lease.owner
        return {"completed": True}

    assert process_one_job(factory, owner=uuid.uuid4(), handlers={"inspect": handler})
    with admin.connect() as db:
        status, result = db.execute(
            text("SELECT status,result FROM background_jobs WHERE effect_key=:key"),
            {"key": f"b05:{suffix}:worker-success"},
        ).one()
        assert status == "succeeded" and result == {"completed": True}

    with Session(engine) as db, db.begin():
        enqueue_job(
            db,
            kind="retry",
            payload={},
            effect_key=f"b05:{suffix}:worker-retry",
        )

    def failure(_lease):
        raise RuntimeError("synthetic exception text must not persist")

    assert process_one_job(
        factory,
        owner=uuid.uuid4(),
        handlers={"retry": failure},
        retry_after=timedelta(minutes=1),
    )
    with admin.connect() as db:
        status, failure_code = db.execute(
            text("SELECT status,last_error FROM background_jobs WHERE effect_key=:key"),
            {"key": f"b05:{suffix}:worker-retry"},
        ).one()
        assert status == "queued" and failure_code == "RuntimeError"
