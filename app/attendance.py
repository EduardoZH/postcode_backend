"""B08 — monthly attendance for a visible branch.

``visitor_counts`` keeps the CSV-compatible natural key ``(office_id, month)`` and the
physical ``count``/``source`` columns, while the API exposes ``visitor_count`` and a
versioned Attendance entity. PUT serializes with the office lock used by the metering
periods, so a later B13 close cannot interleave with an attendance write.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db, office_scope_predicate, session_business_date
from app.branches import _err
from app.commands import append_audit, require_if_match, require_if_none_match
from app.metering import month_key
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

PUT_ATTENDANCE = "PUT /branches/{id}/attendance/{month}"
_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
MAX_VISITOR_COUNT = 2_147_483_647


def parse_month(value: str) -> date:
    """Shared calendar-month parser for attendance and comfort.

    PostgreSQL ``date`` supports years 0001–9999, so ``0000`` is a bad request
    instead of a server error.
    """
    match = _MONTH_RE.fullmatch(value)
    if match is None:
        raise _err(400, "BAD_REQUEST")
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= year <= 9999:
        raise _err(400, "BAD_REQUEST")
    return date(year, month, 1)


def _actions_from_row(
    context: dict, month: date, office_status: str, period_status: str | None
) -> list[str]:
    if context.get("role") != "E" or office_status != "active":
        return []
    business_month = session_business_date(context.get("demo", False)).replace(day=1)
    if month > business_month or period_status == "closed":
        return []
    return [PUT_ATTENDANCE]


class AttendanceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visitor_count: StrictInt = Field(ge=0, le=MAX_VISITOR_COUNT)
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value


def _period_closed(db: Session, office_id: str, month: date) -> bool:
    return (
        db.scalar(
            text("""
                SELECT status FROM reading_periods
                WHERE office_id = :office_id AND month = :month
            """),
            {"office_id": office_id, "month": month},
        )
        == "closed"
    )


def _record(
    context: dict,
    office_id: str,
    office_status: str,
    period_status: str | None,
    row: dict,
) -> dict:
    month = row["month"]
    return {
        "id": row["id"],
        "version": row["version"],
        "allowed_actions": _actions_from_row(context, month, office_status, period_status),
        "branch_id": office_id,
        "month": month_key(month),
        "visitor_count": row["count"],
        "author_id": row["author_id"],
    }


@router.get("/branches/{id}/attendance")
def get_attendance(
    id: str,
    month: str = Query(...),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    normalized = parse_month(month)
    predicate, params = office_scope_predicate(context, alias="o")
    # Scope, the current office status, the period state and the attendance row are
    # read by one statement, so a concurrent move out of scope cannot be half-observed.
    row = (
        db.execute(
            text(f"""
                SELECT o.office_id, o.status AS office_status,
                       v.id, v.version, v.month, v.count, v.author_id,
                       rp.status AS period_status
                FROM offices o
                LEFT JOIN visitor_counts v
                  ON v.office_id = o.office_id AND v.month = :month
                LEFT JOIN reading_periods rp
                  ON rp.office_id = o.office_id AND rp.month = :month
                WHERE o.office_id = :office_id AND {predicate}
            """),
            {**params, "office_id": id, "month": normalized},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    record = (
        _record(context, id, row["office_status"], row["period_status"], dict(row))
        if row["id"] is not None
        else None
    )
    return {"month": month_key(normalized), "record": record}


@router.put("/branches/{id}/attendance/{month}")
def put_attendance(
    id: str,
    month: str,
    body: AttendanceInput,
    request: Request,
    if_match: str | None = Header(None),
    if_none_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "E":
        raise _err(403, "FORBIDDEN")
    normalized = parse_month(month)
    business_date = session_business_date(context.get("demo", False))
    if normalized > business_date.replace(day=1):
        raise _err(422, "VALIDATION_ERROR")
    if if_match is not None and if_none_match is not None:
        raise _err(400, "BAD_REQUEST")

    predicate, params = office_scope_predicate(context, alias="o")
    office = (
        db.execute(
            text(f"""
                SELECT o.office_id, o.status FROM offices o
                WHERE o.office_id = :office_id AND {predicate} FOR UPDATE OF o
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
    # B13 will close the period under the same office lock; any record is open.
    if _period_closed(db, id, normalized):
        raise _err(409, "PERIOD_CLOSED")

    existing = (
        db.execute(
            text("""
                SELECT id, version, count, author_id, source FROM visitor_counts
                WHERE office_id = :office_id AND month = :month FOR UPDATE
            """),
            {"office_id": id, "month": normalized},
        )
        .mappings()
        .first()
    )
    if if_none_match is not None:
        require_if_none_match(if_none_match)
        if existing is not None:
            raise _err(412, "VERSION_CONFLICT")
        expected_version = None
    else:
        expected_version = require_if_match(if_match)
        if existing is None or existing["version"] != expected_version:
            raise _err(412, "VERSION_CONFLICT")

    actor_id = context["actor_id"]
    now = datetime.now(UTC)
    if existing is not None:
        new_version = expected_version + 1
        db.execute(
            text("""
                UPDATE visitor_counts SET count = :count, author_id = :author,
                  version = :version, updated_at = :now
                WHERE id = :id
            """),
            {
                "count": body.visitor_count,
                "author": actor_id,
                "version": new_version,
                "now": now,
                "id": existing["id"],
            },
        )
        record_id = existing["id"]
        before = {
            "visitor_count": existing["count"],
            "author_id": existing["author_id"],
            "version": existing["version"],
        }
    else:
        new_version = 1
        record_id = str(uuid.uuid4())
        db.execute(
            text("""
                INSERT INTO visitor_counts(
                  id, office_id, month, count, source, author_id, version,
                  created_at, updated_at)
                VALUES (:id, :office_id, :month, :count, 'api', :author, 1, :now, :now)
            """),
            {
                "id": record_id,
                "office_id": id,
                "month": normalized,
                "count": body.visitor_count,
                "author": actor_id,
                "now": now,
            },
        )
        before = {}

    append_audit(
        db,
        actor_id=actor_id,
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=get_request_id(request),
        entity_type="attendance",
        entity_id=record_id,
        reason=body.reason,
        before=before,
        after={
            "branch_id": id,
            "month": month_key(normalized),
            "visitor_count": body.visitor_count,
            "author_id": actor_id,
            "version": new_version,
        },
    )
    db.commit()
    row = {
        "id": record_id,
        "version": new_version,
        "month": normalized,
        "count": body.visitor_count,
        "author_id": actor_id,
    }
    return _record(context, id, office["status"], None, row)
