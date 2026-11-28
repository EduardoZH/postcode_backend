"""Cookie session authentication and SQL access policy primitives (B04)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import (
    demo_database_urls,
    demo_enabled,
    limited_runtime_role,
    make_engine,
    make_session_factory,
)
from app.state import AppState, get_app_state

router = APIRouter(prefix="/api/v1")
_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("B04 fixed dummy password")
_SESSION_COOKIE = re.compile(r"(l1_|d1_)[A-Za-z0-9_-]{43}")


def valid_region_id(value: str) -> bool:
    return re.fullmatch(r"[1-9][0-9]{0,9}", value) is not None and int(value) <= 2147483647


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login: str
    password: str


class ContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context_id: str


class DemoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: str


def get_primary_db(state: AppState = Depends(get_app_state)):
    if state.session_factory is None:
        raise HTTPException(503)
    db: Session = state.session_factory()
    try:
        try:
            if limited_runtime_role(db) is not True:
                raise _err(503, "SERVICE_UNAVAILABLE")
        except SQLAlchemyError:
            raise _err(503, "SERVICE_UNAVAILABLE") from None
        yield db
    finally:
        db.close()


def get_db(request: Request, state: AppState = Depends(get_app_state)):
    authorization = request.headers.get("authorization", "")
    if authorization.strip().lower().split(maxsplit=1)[:1] == ["bearer"]:
        raise _err(401, "UNAUTHENTICATED")
    # Only explicitly tagged new tokens select a database. Legacy untyped tokens
    # are rejected so an old random ID can never be tried against the wrong DB.
    token = _SESSION_COOKIE.fullmatch(request.cookies.get("session", ""))
    if (
        token is None
        or base64.urlsafe_b64encode(base64.urlsafe_b64decode(token[0][3:] + "="))
        .decode()
        .rstrip("=")
        != token[0][3:]
    ):
        raise _err(401, "UNAUTHENTICATED")
    if token[1] == "l1_":
        yield from get_primary_db(state)
        return
    yield from get_demo_db(state)


def get_demo_db(state: AppState = Depends(get_app_state)):
    if not demo_enabled():
        raise _err(403, "FORBIDDEN")
    url = os.getenv("DEMO_DATABASE_URL", "")
    app_url = os.getenv("DATABASE_URL", "")
    try:
        primary_url, demo_url = demo_database_urls(app_url, url)
    except ValueError:
        raise _err(503, "SERVICE_UNAVAILABLE") from None
    if state.engine is None:
        raise _err(503, "SERVICE_UNAVAILABLE")
    try:
        with state.engine.connect() as connection:
            if (
                connection.scalar(text("SELECT current_database()")) != primary_url.database
                or limited_runtime_role(connection) is not True
            ):
                raise _err(503, "SERVICE_UNAVAILABLE")
    except SQLAlchemyError:
        raise _err(503, "SERVICE_UNAVAILABLE") from None
    if state.demo_session_factory is None:
        state.demo_engine = make_engine(url)
        state.demo_session_factory = make_session_factory(state.demo_engine)
    db: Session = state.demo_session_factory()
    try:
        try:
            actual_database = db.scalar(text("SELECT current_database()"))
            limited = limited_runtime_role(db)
        except SQLAlchemyError:
            raise _err(503, "SERVICE_UNAVAILABLE") from None
        if actual_database != demo_url.database or limited is not True:
            raise _err(503, "SERVICE_UNAVAILABLE")
        yield db
    finally:
        db.close()


def _err(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail=code, headers={"X-Error-Code": code})


def _csrf_key() -> bytes:
    value = os.getenv("CSRF_HMAC_KEY", "")
    if len(value) < 32:
        raise HTTPException(503, detail="CSRF key unavailable")
    return value.encode()


def csrf_for(session_hash: str) -> str:
    digest = hmac.new(_csrf_key(), session_hash.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _cookie_secure(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else ""
    trusted = os.getenv("TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128").split(",")
    try:
        address = ipaddress.ip_address(peer)
        if any(address in ipaddress.ip_network(cidr.strip()) for cidr in trusted if cidr.strip()):
            return request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    except ValueError:
        pass
    return False


def session_business_date(demo: bool) -> date:
    return date(2026, 11, 26) if demo else datetime.now(ZoneInfo("Europe/Moscow")).date()


def _contexts(db: Session, actor_id: str, demo: bool = False) -> list[dict]:
    business_date = session_business_date(demo)
    rows = (
        db.execute(
            text("""
      SELECT 'a:'||a.id AS id, 'assignment' AS kind, a.id AS ref_id,
             a.id AS assignment_id, a.role,
             s.kind AS scope_kind,s.id AS scope_id,s.label,a.user_id AS principal,
             NULL::text AS delegation
      FROM assignments a JOIN access_scopes s ON (s.kind,s.id)=(a.scope_kind,a.scope_id)
      JOIN users u ON u.id=a.user_id
      WHERE a.user_id=:uid AND a.status='active' AND u.status='active'
        AND ((a.role='E' AND a.scope_kind='branch') OR
             (a.role='M' AND a.scope_kind='organization') OR
             (a.role='Z' AND a.scope_kind='zone') OR
             (a.role='R' AND a.scope_kind IN ('region','network')) OR
             (a.role='A' AND a.scope_kind='network'))
        AND a.valid_from<=:business_date
        AND (a.valid_until IS NULL OR a.valid_until>=:business_date)
      UNION ALL
      SELECT 'd:'||d.id,'substitution',d.id,a.id,d.role,s.kind,s.id,s.label,
             d.principal_user_id,d.id
      FROM substitutions d JOIN assignments a ON a.id=d.from_assignment_id
      JOIN access_scopes s ON (s.kind,s.id)=(d.scope_kind,d.scope_id)
      JOIN users actor ON actor.id=d.to_user_id JOIN users principal ON principal.id=a.user_id
      WHERE d.to_user_id=:uid AND d.status='active' AND d.start_date<=:business_date
        AND d.end_date>=:business_date AND d.revoked_at IS NULL
        AND a.status='active' AND actor.status='active'
        AND d.scope_kind=a.scope_kind AND d.scope_id=a.scope_id AND d.role=a.role
        AND d.principal_user_id=a.user_id AND d.to_user_id<>a.user_id
        AND ((a.role='E' AND a.scope_kind='branch') OR
             (a.role='M' AND a.scope_kind='organization') OR
             (a.role='Z' AND a.scope_kind='zone') OR
             (a.role='R' AND a.scope_kind IN ('region','network')) OR
             (a.role='A' AND a.scope_kind='network'))
        AND principal.status='active' AND a.valid_from<=:business_date
        AND (a.valid_until IS NULL OR a.valid_until>=:business_date)
      ORDER BY id
    """),
            {"uid": actor_id, "business_date": business_date},
        )
        .mappings()
        .all()
    )
    return [
        dict(row)
        for row in rows
        if row["scope_kind"] != "region" or valid_region_id(row["scope_id"])
    ]


def _context_public(row: dict) -> dict:
    result = {
        "id": row["id"],
        "role": row["role"],
        "scope": {"kind": row["scope_kind"], "id": row["scope_id"], "label": row["label"]},
        "principal_user_id": row["principal"],
    }
    if row["delegation"]:
        result["delegation_id"] = row["delegation"]
    return result


def _session_payload(
    db: Session, actor_id: str, active_id: str, csrf: str, demo: bool = False
) -> dict:
    user = (
        db.execute(text("SELECT id,full_name FROM users WHERE id=:id"), {"id": actor_id})
        .mappings()
        .one()
    )
    rows = _contexts(db, actor_id, demo=demo)
    active = next((row for row in rows if row["id"] == active_id), None)
    if active is None:
        raise _err(403, "CONTEXT_EXPIRED")
    menu_by_role = {
        "E": ["my_day", "branch"],
        "M": ["my_day", "organization"],
        "Z": ["my_day", "zone"],
        "R": ["my_day", "region"],
        "A": ["my_day", "settings"],
    }
    caps = ["session.read"]
    menu_keys = menu_by_role[active["role"]]
    if active["role"] in {"E", "M", "Z", "R"}:
        # Business screens of the G2 demo build: registry, meters and the reading
        # journal. Every capability names an existing route only.
        caps.extend(["GET /branches", "GET /equipment", "GET /readings"])
        menu_keys = [*menu_keys, "branches", "meters", "resources"]
    if active["role"] == "Z":
        caps.append("POST /equipment")
    if active["role"] == "E":
        caps.append("POST /readings")
    if active["role"] == "A":
        # The administrator keeps the technical catalogue screen and never receives
        # the business journal or equipment commands.
        caps.append("GET /directories")
        menu_keys = [*menu_keys, "dirs"]
    business_date = session_business_date(demo)
    return {
        "actor": {"id": user["id"], "full_name": user["full_name"]},
        "contexts": [_context_public(row) for row in rows],
        "active_context": _context_public(active),
        "business_date": business_date.isoformat(),
        "time_zone": "Europe/Moscow",
        "csrf_token": csrf,
        "menu_keys": menu_keys,
        "capabilities": caps,
    }


def _new_session(
    db: Session, user: dict, context: dict, request: Request, response: Response, demo: bool = False
) -> tuple[str, str]:
    opaque = ("d1_" if demo else "l1_") + secrets.token_urlsafe(32)
    key = hashlib.sha256(opaque.encode()).hexdigest()
    now = datetime.now(UTC)
    seconds = int(os.getenv("SESSION_TTL_SECONDS", "28800"))
    if not 60 <= seconds <= 2592000:
        raise HTTPException(503, detail="Invalid session lifetime configuration")
    expires = now + timedelta(seconds=seconds)
    db.execute(
        text(
            "INSERT INTO sessions(id_hash,actor_id,context_id,context_type,created_at,expires_at) "
            "VALUES (:hash,:actor,:ctx,:type,:now,:expires)"
        ),
        {
            "hash": key,
            "actor": user["id"],
            "ctx": context["ref_id"],
            "type": context["kind"],
            "now": now,
            "expires": expires,
        },
    )
    db.commit()
    response.set_cookie(
        "session",
        opaque,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
        expires=expires,
        path="/",
    )
    return key, csrf_for(key)


def _auth(
    request: Request,
    db: Session,
    require_csrf: bool = False,
    *,
    allow_missing_context: bool = False,
    recover_context: bool = False,
) -> tuple[dict, dict | None, str]:
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("authorization"):
        raise _err(401, "UNAUTHENTICATED")
    opaque = request.cookies.get("session")
    if not opaque:
        raise _err(401, "UNAUTHENTICATED")
    key = hashlib.sha256(opaque.encode()).hexdigest()
    row = db.execute(text("SELECT * FROM sessions WHERE id_hash=:h"), {"h": key}).mappings().first()
    now = datetime.now(UTC)
    if row is None or row["revoked_at"] is not None or row["expires_at"] <= now:
        raise _err(401, "UNAUTHENTICATED")
    if require_csrf:
        token = request.headers.get("x-csrf-token", "")
        try:
            valid_csrf = hmac.compare_digest(token, csrf_for(key))
        except (TypeError, ValueError):
            valid_csrf = False
        if not valid_csrf:
            raise _err(403, "CSRF_INVALID")
    demo = request.cookies.get("session", "").startswith("d1_")
    actor = (
        db.execute(text("SELECT id,status FROM users WHERE id=:id"), {"id": row["actor_id"]})
        .mappings()
        .one_or_none()
    )
    if actor is None or actor["status"] != "active":
        raise _err(401, "UNAUTHENTICATED")
    contexts = _contexts(db, row["actor_id"], demo=demo)
    ident = ("a:" if row["context_type"] == "assignment" else "d:") + row["context_id"]
    context = next((c for c in contexts if c["id"] == ident), None)
    if context is None and not allow_missing_context:
        own = next((c for c in contexts if c["kind"] == "assignment"), None)
        if not recover_context or own is None:
            raise _err(403, "CONTEXT_EXPIRED")
        updated = db.execute(
            text("""
                UPDATE sessions SET context_id=:ctx,context_type='assignment'
                WHERE id_hash=:h AND context_id=:old AND context_type=:type
                  AND revoked_at IS NULL AND expires_at>clock_timestamp()
                RETURNING id_hash
            """),
            {"ctx": own["ref_id"], "h": key, "old": row["context_id"], "type": row["context_type"]},
        ).scalar_one_or_none()
        if updated is None:
            raise _err(403, "CONTEXT_EXPIRED")
        db.commit()
        context = own
    return dict(row), context, key


def cookie_context(request: Request, db: Session = Depends(get_db)) -> dict:
    """Reusable dependency for future cookie-authenticated commands."""
    unsafe = request.method not in {"GET", "HEAD", "OPTIONS"}
    row, context, _ = _auth(request, db, require_csrf=unsafe)
    assert context is not None
    result = {
        "actor_id": row["actor_id"],
        "principal_user_id": context["principal"],
        "assignment_id": context["assignment_id"],
        "demo": request.cookies.get("session", "").startswith("d1_"),
        **context,
    }
    if context["delegation"]:
        result["delegation_id"] = context["delegation"]
    return result


@router.post("/session")
def login(
    body: LoginInput,
    request: Request,
    response: Response,
    db: Session = Depends(get_primary_db),
):
    email = body.login.strip().lower()
    if "@" not in email or len(email) > 320:
        email = "invalid"
    bucket = hashlib.sha256(
        (email + "|" + (request.client.host if request.client else "unknown")).encode()
    ).hexdigest()
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:bucket,0))"),
        {"bucket": bucket},
    )
    rec = (
        db.execute(
            text("SELECT attempts,window_started FROM login_attempts WHERE bucket=:b FOR UPDATE"),
            {"b": bucket},
        )
        .mappings()
        .first()
    )
    now = datetime.now(UTC)
    if rec and rec["window_started"] + timedelta(minutes=15) > now and rec["attempts"] >= 5:
        raise HTTPException(
            429,
            detail="RATE_LIMITED",
            headers={"X-Error-Code": "RATE_LIMITED", "Retry-After": "900"},
        )
    user = (
        db.execute(
            text(
                "SELECT id,full_name,password_hash,status FROM users WHERE normalized_email=:email"
            ),
            {"email": email},
        )
        .mappings()
        .first()
    )
    valid = False
    try:
        candidate_hash = user["password_hash"] if user and user["password_hash"] else _DUMMY_HASH
        password_ok = _hasher.verify(candidate_hash, body.password)
        valid = bool(user and user["password_hash"] and password_ok)
    except (VerificationError, VerifyMismatchError):
        valid = False
    if not valid or user["status"] != "active":
        if rec and rec["window_started"] + timedelta(minutes=15) > now:
            db.execute(
                text("UPDATE login_attempts SET attempts=attempts+1 WHERE bucket=:b"), {"b": bucket}
            )
        else:
            db.execute(
                text(
                    "INSERT INTO login_attempts(bucket,attempts,window_started) VALUES (:b,1,:n) "
                    "ON CONFLICT(bucket) DO UPDATE SET attempts=1,window_started=:n"
                ),
                {"b": bucket, "n": now},
            )
        db.commit()
        raise _err(401, "UNAUTHENTICATED")
    db.execute(text("DELETE FROM login_attempts WHERE bucket=:b"), {"b": bucket})
    rows = _contexts(db, user["id"])
    if not rows:
        db.commit()
        raise _err(403, "FORBIDDEN")
    chosen = rows[0]
    db.commit()
    key, csrf = _new_session(db, dict(user), chosen, request, response)
    return _session_payload(db, user["id"], chosen["id"], csrf)


@router.get("/session")
def get_session(request: Request, db: Session = Depends(get_db)):
    row, context, key = _auth(request, db, recover_context=True)
    assert context is not None
    demo = request.cookies.get("session", "").startswith("d1_")
    return _session_payload(
        db,
        row["actor_id"],
        context["id"],
        csrf_for(key),
        demo=demo,
    )


@router.put("/session/context")
def select_context(body: ContextInput, request: Request, db: Session = Depends(get_db)):
    row, _, key = _auth(request, db, True)
    demo = request.cookies.get("session", "").startswith("d1_")
    allowed = {c["id"]: c for c in _contexts(db, row["actor_id"], demo=demo)}
    selected = allowed.get(body.context_id)
    if selected is None:
        raise _err(403, "FORBIDDEN")
    typ, ref = selected["kind"], selected["ref_id"]
    db.execute(
        text("UPDATE sessions SET context_id=:ctx,context_type=:type WHERE id_hash=:h"),
        {"ctx": ref, "type": typ, "h": key},
    )
    db.commit()
    return _session_payload(db, row["actor_id"], body.context_id, csrf_for(key), demo=demo)


@router.post("/session/logout", status_code=204)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    row, _, key = _auth(request, db, True, allow_missing_context=True)
    db.execute(text("UPDATE sessions SET revoked_at=now() WHERE id_hash=:h"), {"h": key})
    db.commit()
    response.delete_cookie(
        "session", path="/", httponly=True, samesite="lax", secure=_cookie_secure(request)
    )
    response.status_code = 204
    response.body = b""
    return response


@router.get("/demo/personas")
def demo_personas(
    limit: str = Query("50"),
    cursor: str | None = None,
    db: Session = Depends(get_demo_db),
):
    try:
        page_size = int(limit)
    except (TypeError, ValueError):
        raise _err(400, "BAD_REQUEST") from None
    if not 1 <= page_size <= 200 or (
        cursor is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cursor)
    ):
        raise _err(400, "BAD_REQUEST")
    business_date = date(2026, 11, 26)
    if cursor is not None:
        exists = db.execute(
            text("SELECT 1 FROM users WHERE id=:id AND synthetic=true"), {"id": cursor}
        ).scalar_one_or_none()
        if exists is None:
            raise _err(400, "BAD_REQUEST")
    rows = (
        db.execute(
            text("""SELECT u.id,u.full_name,a.role,s.kind,s.id AS scope_id,s.label
        FROM users u
        JOIN LATERAL (
          SELECT a.role,a.scope_kind,a.scope_id FROM assignments a
          WHERE a.user_id=u.id AND a.status='active' AND a.valid_from<=:business_date
            AND (a.valid_until IS NULL OR a.valid_until>=:business_date)
            AND (a.scope_kind <> 'region' OR CASE
              WHEN a.scope_id ~ '^[1-9][0-9]{0,9}$' THEN a.scope_id::bigint <= 2147483647
              ELSE false END)
            AND ((a.role='E' AND a.scope_kind='branch') OR
                 (a.role='M' AND a.scope_kind='organization') OR
                 (a.role='Z' AND a.scope_kind='zone') OR
                 (a.role='R' AND a.scope_kind IN ('region','network')) OR
                 (a.role='A' AND a.scope_kind='network'))
          ORDER BY a.id LIMIT 1
        ) a ON true
        JOIN access_scopes s ON (s.kind,s.id)=(a.scope_kind,a.scope_id)
        WHERE u.synthetic=true AND u.status='active' AND u.id > :cursor
        ORDER BY u.id LIMIT :n"""),
            {"cursor": cursor or "", "n": page_size + 1, "business_date": business_date},
        )
        .mappings()
        .all()
    )
    entries = [
        {
            "id": r["id"],
            "full_name": r["full_name"],
            "role": r["role"],
            "scope": {"kind": r["kind"], "id": r["scope_id"], "label": r["label"]},
        }
        for r in rows[:page_size]
    ]
    return {
        "items": entries,
        "next_cursor": rows[page_size - 1]["id"] if len(rows) > page_size else None,
    }


@router.post("/demo/session")
def demo_session(
    body: DemoInput, request: Request, response: Response, db: Session = Depends(get_demo_db)
):
    user = (
        db.execute(
            text("SELECT id,full_name,status FROM users WHERE id=:id AND synthetic=true"),
            {"id": body.persona_id},
        )
        .mappings()
        .first()
    )
    if not user or user["status"] != "active":
        raise _err(404, "NOT_FOUND")
    contexts = _contexts(db, user["id"], demo=True)
    if not contexts:
        raise _err(404, "NOT_FOUND")
    key, csrf = _new_session(db, dict(user), contexts[0], request, response, demo=True)
    return _session_payload(db, user["id"], contexts[0]["id"], csrf, demo=True)


def office_scope_predicate(context: dict, alias: str = "o") -> tuple[str, dict]:
    """Reusable SQL WHERE fragment, applied before search, count and pagination."""
    kind = context["scope_kind"]
    ident = context["scope_id"]
    if kind == "branch":
        return f"{alias}.office_id = :scope_id", {"scope_id": ident}
    if kind == "organization":
        return f"{alias}.organization_id = :scope_id", {"scope_id": ident}
    if kind == "zone":
        return f"{alias}.zone_id = :scope_id", {"scope_id": ident}
    if kind == "region":
        if not valid_region_id(ident):
            raise _err(403, "SCOPE_FORBIDDEN")
        return f"{alias}.region_code = :scope_id", {"scope_id": int(ident)}
    if kind == "network":
        return ("FALSE", {}) if context.get("role") == "A" else ("TRUE", {})
    raise _err(403, "SCOPE_FORBIDDEN")


def scoped_office_lookup(db: Session, context: dict, office_id: str) -> dict:
    """Resolve a branch only inside the active scope; hidden and absent IDs match."""
    predicate, params = office_scope_predicate(context)
    row = (
        db.execute(
            text(f"SELECT o.office_id FROM offices o WHERE {predicate} AND o.office_id=:office_id"),
            {**params, "office_id": office_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    return dict(row)
