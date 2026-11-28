"""B08 — comfort observations for a visible branch."""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db, office_scope_predicate, session_business_date
from app.attendance import parse_month
from app.branches import _err, _parse_limit
from app.commands import (
    CommandResponse,
    append_audit,
    execute_idempotently,
    fingerprint,
    parse_idempotency_key,
)
from app.metering import month_key
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

_DECIMAL_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_CURSOR_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CURSOR_VERSION = 1


def _encode_cursor(
    context: dict, office_id: str, month: date, observed_on: date, record_id: str
) -> str:
    payload = json.dumps(
        {
            "v": _CURSOR_VERSION,
            "c": context["id"],
            "o": office_id,
            "m": month_key(month),
            "d": observed_on.isoformat(),
            "i": record_id,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_comfort_cursor(
    cursor: str, context: dict, office_id: str, month: date
) -> tuple[date, str]:
    try:
        if not _CURSOR_RE.fullmatch(cursor):
            raise ValueError
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("v") != _CURSOR_VERSION
            or payload.get("c") != context["id"]
            or payload.get("o") != office_id
            or payload.get("m") != month_key(month)
        ):
            raise ValueError
        observed_on = date.fromisoformat(str(payload["d"]))
        record_id = str(payload["i"])
        if not record_id:
            raise ValueError
    except (ValueError, TypeError, KeyError, binascii.Error, json.JSONDecodeError):
        raise _err(400, "BAD_REQUEST") from None
    return observed_on, record_id


class ComfortInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observed_on: date
    temperature_c: str
    complaint: str | None = None

    @field_validator("temperature_c")
    @classmethod
    def finite_temperature(cls, value: str) -> str:
        if not _DECIMAL_RE.fullmatch(value):
            raise ValueError("Temperature must be a decimal string")
        try:
            if not Decimal(value).is_finite():
                raise ValueError("Temperature must be finite")
        except InvalidOperation:
            raise ValueError("Temperature must be finite") from None
        return value

    @field_validator("complaint")
    @classmethod
    def nonempty_complaint(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Complaint must not be blank")
        return value


def _payload(row: dict) -> dict:
    return {
        "id": row["id"],
        "version": row["version"],
        "allowed_actions": [],
        "branch_id": row["office_id"],
        "observed_on": row["observed_on"].isoformat(),
        "temperature_c": format(row["temperature_c"], "f"),
        "complaint": row["complaint"],
        "author_id": row["author_id"],
    }


@router.get("/branches/{id}/comfort")
def get_comfort(
    id: str,
    month: str = Query(...),
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    normalized = parse_month(month)
    page_size = _parse_limit(limit)
    after = _decode_comfort_cursor(cursor, context, id, normalized) if cursor is not None else None
    predicate, params = office_scope_predicate(context, alias="o")
    # date supports 9999-12-31, so 9999-12 has no next month.
    following = (
        None
        if normalized == date(9999, 12, 1)
        else (
            date(normalized.year + 1, 1, 1)
            if normalized.month == 12
            else date(normalized.year, normalized.month + 1, 1)
        )
    )
    page_params: dict = {
        **params,
        "office_id": id,
        "start": normalized,
        "following": following,
        "limit": page_size + 1,
    }
    keyset = ""
    if after is not None:
        keyset = "AND (c.observed_on, c.id) > (:after_date, :after_id)"
        page_params.update({"after_date": after[0], "after_id": after[1]})
    # Scope and rows come from one statement. An office that leaves the scope before
    # this statement starts yields no row at all, never a page with stale data.
    rows = (
        db.execute(
            text(f"""
                WITH office AS (
                    SELECT o.office_id FROM offices o
                    WHERE o.office_id = :office_id AND {predicate}
                )
                SELECT c.id, c.version, c.office_id, c.observed_on, c.temperature_c,
                       c.complaint, c.author_id
                FROM office
                LEFT JOIN comfort_reports c
                  ON c.office_id = office.office_id
                 AND c.observed_on >= :start
                 AND (CAST(:following AS date) IS NULL OR c.observed_on < :following) {keyset}
                ORDER BY c.observed_on, c.id
                LIMIT :limit
            """),
            page_params,
        )
        .mappings()
        .all()
    )
    if not rows:
        raise _err(404, "NOT_FOUND")
    records = [dict(row) for row in rows if row["id"] is not None]
    items = [_payload(row) for row in records[:page_size]]
    next_cursor = None
    if len(records) > page_size:
        last = records[page_size - 1]
        next_cursor = _encode_cursor(context, id, normalized, last["observed_on"], last["id"])
    return {"items": items, "next_cursor": next_cursor}


@router.post("/branches/{id}/comfort", status_code=201)
def post_comfort(
    id: str,
    body: ComfortInput,
    request: Request,
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "E":
        raise _err(403, "FORBIDDEN")
    business_date = session_business_date(context.get("demo", False))
    if body.observed_on > business_date:
        raise _err(422, "VALIDATION_ERROR")

    def _authorize(session: Session) -> None:
        predicate, params = office_scope_predicate(context, alias="o")
        office = (
            session.execute(
                text(f"""
                    SELECT o.office_id, o.status FROM offices o
                    WHERE o.office_id = :office_id AND {predicate}
                """),
                {**params, "office_id": id},
            )
            .mappings()
            .first()
        )
        if office is None:
            raise _err(404, "NOT_FOUND")
        if office["status"] != "active":
            raise _err(409, "BRANCH_INACTIVE")

    _authorize(db)
    key = parse_idempotency_key(idempotency_key)
    request_fingerprint = fingerprint(
        "POST", f"/api/v1/branches/{id}/comfort", body.model_dump(mode="json")
    )
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _cmd() -> CommandResponse:
        record_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        temperature = Decimal(body.temperature_c)
        db.execute(
            text("""
                INSERT INTO comfort_reports(
                  id, office_id, observed_on, temperature_c, complaint, author_id,
                  version, created_at)
                VALUES (:id, :office_id, :observed_on, :temperature, :complaint,
                  :author_id, 1, :now)
            """),
            {
                "id": record_id,
                "office_id": id,
                "observed_on": body.observed_on,
                "temperature": temperature,
                "complaint": body.complaint,
                "author_id": actor_id,
                "now": now,
            },
        )
        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="comfort",
            entity_id=record_id,
            reason="comfort observation",
            after={
                "branch_id": id,
                "observed_on": body.observed_on.isoformat(),
                "temperature_c": body.temperature_c,
                "complaint": body.complaint,
                "author_id": actor_id,
                "version": 1,
            },
        )
        payload = {
            "id": record_id,
            "version": 1,
            "allowed_actions": [],
            "branch_id": id,
            "observed_on": body.observed_on.isoformat(),
            "temperature_c": body.temperature_c,
            "complaint": body.complaint,
            "author_id": actor_id,
        }
        return CommandResponse(201, payload, {}, payload)

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key,
        request_fingerprint=request_fingerprint,
        authorize=_authorize,
        command=_cmd,
    )
    db.commit()
    return outcome.body
