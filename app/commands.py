"""Transactional primitives shared by business commands.

Every function accepts the caller's Session; callers own the outer transaction.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

_ETAG = re.compile(r'^"([1-9][0-9]*)"$')
_SAFE_HEADERS = {"etag", "location", "retry-after", "content-type"}


def require_if_match(value: str | None) -> int:
    if value is None:
        raise HTTPException(428, headers={"X-Error-Code": "PRECONDITION_REQUIRED"})
    match = _ETAG.fullmatch(value)
    if not match:
        raise HTTPException(400, headers={"X-Error-Code": "BAD_REQUEST"})
    return int(match.group(1))


def require_if_none_match(value: str | None) -> None:
    if value is None:
        raise HTTPException(428, headers={"X-Error-Code": "PRECONDITION_REQUIRED"})
    if value.strip() != "*":
        raise HTTPException(400, headers={"X-Error-Code": "BAD_REQUEST"})


def entity_tag(version: int) -> str:
    if version < 1:
        raise ValueError("Version must be positive")
    return f'"{version}"'


def parse_idempotency_key(value: str | None) -> uuid.UUID:
    if value is None:
        raise HTTPException(428, headers={"X-Error-Code": "PRECONDITION_REQUIRED"})
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise HTTPException(400, headers={"X-Error-Code": "BAD_REQUEST"}) from None
    if str(parsed) != value.lower():
        raise HTTPException(400, headers={"X-Error-Code": "BAD_REQUEST"})
    return parsed


def _conflict() -> HTTPException:
    return HTTPException(412, headers={"X-Error-Code": "VERSION_CONFLICT"})


def lock_versioned(
    session: Session,
    *,
    lock_sql: str,
    params: Mapping[str, Any],
    expected_version: int,
    authorize: Callable[[Session], None],
) -> Mapping[str, Any]:
    """Recheck access and version after acquiring the caller-selected row lock."""
    authorize(session)
    row = session.execute(text(lock_sql), dict(params)).mappings().one_or_none()
    authorize(session)
    if row is None or row.get("version") != expected_version:
        raise _conflict()
    return row


def lock_absent_value(
    session: Session,
    *,
    parent_lock_sql: str,
    params: Mapping[str, Any],
    exists_sql: str,
    authorize: Callable[[Session], None],
) -> None:
    """Serialize a first PUT by locking its extant parent before testing absence."""
    authorize(session)
    parent = session.execute(text(parent_lock_sql), dict(params)).first()
    authorize(session)
    if parent is None or session.execute(text(exists_sql), dict(params)).scalar():
        raise _conflict()


def fingerprint(
    method: str,
    path: str,
    body: Any,
    *,
    parameters: Mapping[str, Any] | None = None,
    file_bytes: bytes | None = None,
) -> bytes:
    """Canonical JSON plus exact uploaded bytes; path includes concrete IDs."""
    document = {
        "method": method.upper(),
        "path": path,
        "body": body,
        "parameters": parameters or {},
        "file_sha256": hashlib.sha256(file_bytes).hexdigest() if file_bytes is not None else None,
    }
    encoded = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).digest()


def _safe_projection(
    value: Any,
    *,
    public_integer_fields: frozenset[tuple[str, str]] = frozenset(),
    path: tuple[str, ...] = (),
) -> Any:
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            name = str(key)
            if re.search(r"secret|password|token|credential", name, re.I):
                if path and (path[0], name) in public_integer_fields and type(item) is int:
                    result[name] = item
                continue
            result[name] = _safe_projection(
                item, public_integer_fields=public_integer_fields, path=(*path, name)
            )
        return result
    if isinstance(value, (list, tuple)):
        return [
            _safe_projection(item, public_integer_fields=public_integer_fields, path=path)
            for item in value
        ]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError("Response projection must contain JSON values")


@dataclass(frozen=True)
class CommandResponse:
    status: int
    body: Mapping[str, Any]
    headers: Mapping[str, str]
    replay_body: Mapping[str, Any]


@dataclass(frozen=True)
class SecretReplay:
    """Marker for one-time secret issuance; replay only its metadata."""

    metadata: Mapping[str, Any]


@dataclass(frozen=True)
class SecretResponse:
    """One-time secret response; secret is sent once and never persisted."""

    status: int
    body: Mapping[str, Any]
    metadata: Mapping[str, Any]
    headers: Mapping[str, str]


def execute_idempotently(
    session: Session,
    *,
    actor_id: str,
    context_id: str,
    key: uuid.UUID,
    request_fingerprint: bytes,
    authorize: Callable[[Session], None],
    command: Callable[[], CommandResponse | SecretReplay | SecretResponse],
    now: datetime | None = None,
    replay_public_integer_fields: frozenset[tuple[str, str]] = frozenset(),
    replay_authorize: Callable[[Session, Mapping[str, Any]], None] | None = None,
) -> CommandResponse:
    """Persist a replay-safe response in one caller transaction.

    Public integer exceptions for regular responses are (top-level field, nested key) pairs.
    ``replay_authorize`` rechecks access to the exact stored result before it is replayed;
    it receives the locked idempotency row (including ``response_body``).
    """
    now = now or datetime.now(UTC)
    # Leave margin for the DB created_at timestamp to be slightly later than app time.
    expires = now + timedelta(hours=24, minutes=1)
    authorize(session)
    session.execute(
        text("""
      INSERT INTO idempotency_records(actor_id,context_id,idempotency_key,fingerprint,expires_at)
      VALUES (:actor,:context,:key,:fingerprint,:expires)
      ON CONFLICT (actor_id,context_id,idempotency_key) DO UPDATE SET
        fingerprint=EXCLUDED.fingerprint,response_status=NULL,response_body=NULL,
        response_headers='{}'::jsonb,secret_already_shown=false,
        created_at=now(),expires_at=EXCLUDED.expires_at
      WHERE idempotency_records.expires_at <= :now
    """),
        {
            "actor": actor_id,
            "context": context_id,
            "key": key,
            "fingerprint": request_fingerprint,
            "expires": expires,
            "now": now,
        },
    )
    row = (
        session.execute(
            text("""
      SELECT fingerprint,response_status,response_body,response_headers,secret_already_shown
      FROM idempotency_records WHERE actor_id=:actor AND context_id=:context
      AND idempotency_key=:key FOR UPDATE
    """),
            {"actor": actor_id, "context": context_id, "key": key},
        )
        .mappings()
        .one()
    )
    authorize(session)
    if bytes(row["fingerprint"]) != request_fingerprint:
        raise HTTPException(409, headers={"X-Error-Code": "IDEMPOTENCY_CONFLICT"})
    if row["response_status"] is not None:
        if replay_authorize is not None:
            replay_authorize(session, row)
        if row["secret_already_shown"]:
            body = dict(row["response_body"])
            body["code"] = "SECRET_ALREADY_SHOWN"
            return CommandResponse(200, body, dict(row["response_headers"]), body)
        replay_body = dict(row["response_body"])
        return CommandResponse(
            row["response_status"], replay_body, dict(row["response_headers"]), replay_body
        )
    outcome = command()
    if isinstance(outcome, SecretReplay):
        body = {**_safe_projection(outcome.metadata), "code": "SECRET_ALREADY_SHOWN"}
        status, secret_marker = 200, True
        initial_response = CommandResponse(status, body, {}, body)
    elif isinstance(outcome, SecretResponse):
        body = _safe_projection(outcome.metadata)
        status, secret_marker = 200, True
        initial_response = CommandResponse(
            outcome.status,
            outcome.body,
            {k: v for k, v in outcome.headers.items() if k.lower() in _SAFE_HEADERS},
            body,
        )
    else:
        body = _safe_projection(
            outcome.replay_body, public_integer_fields=replay_public_integer_fields
        )
        status, secret_marker = outcome.status, False
        initial_response = CommandResponse(
            outcome.status,
            outcome.body,
            {k: v for k, v in outcome.headers.items() if k.lower() in _SAFE_HEADERS},
            body,
        )
    headers = (
        {k: v for k, v in outcome.headers.items() if k.lower() in _SAFE_HEADERS}
        if isinstance(outcome, CommandResponse)
        else {}
    )
    session.execute(
        text("""
      UPDATE idempotency_records SET response_status=:status,response_body=CAST(:body AS jsonb),
        response_headers=CAST(:headers AS jsonb),secret_already_shown=:secret
      WHERE actor_id=:actor AND context_id=:context AND idempotency_key=:key
    """),
        {
            "status": status,
            "body": json.dumps(body),
            "headers": json.dumps(headers),
            "secret": secret_marker,
            "actor": actor_id,
            "context": context_id,
            "key": key,
        },
    )
    return initial_response


def append_audit(
    session: Session,
    *,
    actor_id: str,
    principal_id: str,
    delegation_id: str | None,
    context_id: str,
    request_id: str,
    entity_type: str,
    entity_id: str,
    reason: str,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    event_id: uuid.UUID | None = None,
) -> uuid.UUID:
    event_id = event_id or uuid.uuid4()
    values = {
        "id": event_id,
        "actor": actor_id,
        "principal": principal_id,
        "delegation": delegation_id,
        "context": context_id,
        "request": request_id,
        "type": entity_type,
        "entity": entity_id,
        "reason": reason,
        "before": json.dumps(_safe_projection(before or {})),
        "after": json.dumps(_safe_projection(after or {})),
    }
    session.execute(
        text("""
      INSERT INTO audit_events(id,actor_id,principal_id,delegation_id,context_id,request_id,
       entity_type,entity_id,reason,before_state,after_state)
      VALUES (:id,:actor,:principal,:delegation,:context,:request,:type,:entity,:reason,
       CAST(:before AS jsonb),CAST(:after AS jsonb))
    """),
        values,
    )
    return event_id


def enqueue_job(
    session: Session,
    *,
    kind: str,
    payload: Mapping[str, Any],
    effect_key: str,
    run_after: datetime | None = None,
    source_type: str | None = None,
    source_id: str | None = None,
    source_version: int | None = None,
) -> uuid.UUID:
    """Insert a durable effect once; identical effect keys return the existing job id."""
    job_id = uuid.uuid4()
    row = session.execute(
        text("""
      INSERT INTO background_jobs(
        id,kind,payload,effect_key,run_after,source_type,source_id,source_version)
      VALUES (:id,:kind,CAST(:payload AS jsonb),:effect,:run_after,:source_type,:source_id,:version)
      ON CONFLICT(effect_key) DO UPDATE SET effect_key=EXCLUDED.effect_key RETURNING id
    """),
        {
            "id": job_id,
            "kind": kind,
            "payload": json.dumps(_safe_projection(payload)),
            "effect": effect_key,
            "run_after": run_after or datetime.now(UTC),
            "source_type": source_type,
            "source_id": source_id,
            "version": source_version,
        },
    ).scalar_one()
    return row


@dataclass(frozen=True)
class JobLease:
    id: uuid.UUID
    kind: str
    payload: Mapping[str, Any]
    effect_key: str
    owner: uuid.UUID
    until: datetime
    source_type: str | None
    source_id: str | None
    source_version: int | None


def claim_job(
    session: Session,
    *,
    owner: uuid.UUID,
    lease_for: timedelta = timedelta(minutes=2),
    now: datetime | None = None,
) -> JobLease | None:
    """Claim one due job using SKIP LOCKED. Caller must commit before external work."""
    now = now or datetime.now(UTC)
    until = now + lease_for
    row = (
        session.execute(
            text("""
      SELECT id,kind,payload,effect_key,source_type,source_id,source_version
      FROM background_jobs WHERE run_after <= :now AND
        (status='queued' OR (status='running' AND lease_until <= :now))
      ORDER BY run_after,created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
    """),
            {"now": now},
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    session.execute(
        text("""
      UPDATE background_jobs SET status='running',lease_owner=:owner,lease_until=:until,
        attempts=attempts+1,updated_at=:now WHERE id=:id
    """),
        {"owner": owner, "until": until, "now": now, "id": row["id"]},
    )
    return JobLease(
        row["id"],
        row["kind"],
        row["payload"],
        row["effect_key"],
        owner,
        until,
        row["source_type"],
        row["source_id"],
        row["source_version"],
    )


def finish_job(
    session: Session, lease: JobLease, *, result: Mapping[str, Any], now: datetime | None = None
) -> bool:
    """Persist result only while the exact lease is current and unexpired."""
    now = now or datetime.now(UTC)
    changed = session.execute(
        text("""
      UPDATE background_jobs SET status='succeeded',result=CAST(:result AS jsonb),
        lease_owner=NULL,lease_until=NULL,updated_at=:now
      WHERE id=:id AND status='running' AND lease_owner=:owner AND lease_until=:lease_until
        AND lease_until > :now
    """),
        {
            "result": json.dumps(_safe_projection(result)),
            "now": now,
            "id": lease.id,
            "owner": lease.owner,
            "lease_until": lease.until,
        },
    ).rowcount
    return changed == 1


def retry_job(
    session: Session,
    lease: JobLease,
    *,
    failure_code: str,
    retry_after: timedelta = timedelta(seconds=30),
    now: datetime | None = None,
) -> bool:
    """Requeue only a currently owned lease, storing a neutral failure code."""
    now = now or datetime.now(UTC)
    changed = session.execute(
        text("""
      UPDATE background_jobs SET status='queued',run_after=:retry_at,
        lease_owner=NULL,lease_until=NULL,last_error=:failure,updated_at=:now
      WHERE id=:id AND status='running' AND lease_owner=:owner AND lease_until=:lease_until
        AND lease_until > :now
    """),
        {
            "retry_at": now + retry_after,
            "failure": failure_code[:100],
            "now": now,
            "id": lease.id,
            "owner": lease.owner,
            "lease_until": lease.until,
        },
    ).rowcount
    return changed == 1
