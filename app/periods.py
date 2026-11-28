"""B11 — read the monthly metering period for a visible branch."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db, office_scope_predicate, session_business_date
from app.attendance import month_key, parse_month
from app.branches import _err
from app.commands import entity_tag
from app.metering import get_or_create_period

router = APIRouter(prefix="/api/v1")

CLOSE_PERIOD = "POST /branches/{id}/periods/{month}/close"
# Temporary business rule until the close_day_of_next_month setting exists (B13).
DEFAULT_CLOSE_DAY = 5


def _next_month_value(value: date) -> date | None:
    """First day of the following month, or None beyond the SQL date range."""
    if value.year == 9999 and value.month == 12:
        return None
    return date(value.year + 1, 1, 1) if value.month == 12 else date(value.year, value.month + 1, 1)


def _month_end(value: date) -> date:
    """Last calendar day of the month, including the upper date boundary 9999-12."""
    following = _next_month_value(value)
    if following is None:
        return date(9999, 12, 31)
    return following - timedelta(days=1)


def _close_due_on(month: date) -> date:
    """Temporary close deadline: the fifth day of the next month.

    The last representable month has no following month, so its deadline is its own
    last calendar day. The configured ``close_day_of_next_month`` setting arrives with
    the close command in B13.
    """
    following = _next_month_value(month)
    if following is None:
        return date(9999, 12, 31)
    return date(following.year, following.month, DEFAULT_CLOSE_DAY)


@router.get("/branches/{id}/periods/{month}")
def get_period(
    id: str,
    month: str,
    response: Response,
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    normalized = parse_month(month)
    predicate, params = office_scope_predicate(context, alias="o")
    office = (
        db.execute(
            text(f"""
                SELECT o.office_id, o.status FROM offices o
                WHERE o.office_id = :office_id AND {predicate}
                FOR UPDATE OF o
            """),
            {**params, "office_id": id},
        )
        .mappings()
        .first()
    )
    if office is None:
        raise _err(404, "NOT_FOUND")
    period = get_or_create_period(db, office_id=id, month=normalized)
    start, end = normalized, _month_end(normalized)
    # A channel is expected when its series intersects the month. A continuing series is
    # complete only with an active ordinary reading on the last calendar day; a series
    # retired inside the month needs the special final reading on the retirement date.
    # The initial baseline point alone never covers a month.
    expected_meters = db.scalar(
        text("""
            SELECT count(*) FROM meters m JOIN equipment e ON e.id = m.meter_id
            WHERE m.office_id = :office_id
              AND e.valid_from <= :end
              AND (e.valid_to IS NULL OR e.valid_to >= :start)
        """),
        {"office_id": id, "start": start, "end": end},
    )
    missing = (
        db.execute(
            text("""
            SELECT m.meter_id FROM meters m JOIN equipment e ON e.id = m.meter_id
            WHERE m.office_id = :office_id
              AND e.valid_from <= :end
              AND (e.valid_to IS NULL OR e.valid_to >= :start)
              AND NOT EXISTS (
                SELECT 1 FROM readings r
                WHERE r.meter_id = m.meter_id AND r.status = 'active'
                  AND r.reading_date = CASE
                    WHEN e.valid_to IS NOT NULL AND e.valid_to <= :end THEN e.valid_to
                    ELSE :end
                  END
                  AND CASE
                    WHEN e.valid_to IS NOT NULL AND e.valid_to <= :end
                      THEN r.is_final
                    ELSE NOT r.is_baseline AND NOT r.is_final
                  END
              )
            ORDER BY m.meter_id
        """),
            {"office_id": id, "start": start, "end": end},
        )
        .scalars()
        .all()
    )
    business_month = session_business_date(context.get("demo", False)).replace(day=1)
    blocking: list[str] = []
    if period["status"] == "closed":
        blocking.append("PERIOD_CLOSED")
    if normalized >= business_month:
        blocking.append("MONTH_NOT_FINISHED")
    if expected_meters == 0:
        blocking.append("NO_ACTIVE_METERS")
    if missing:
        blocking.append("MISSING_READINGS")
    can_close = period["status"] == "open" and not blocking
    actions = [CLOSE_PERIOD] if can_close and context.get("role") == "M" else []
    payload = {
        "id": period["id"],
        "version": period["version"],
        "allowed_actions": actions,
        "branch_id": id,
        "month": month_key(normalized),
        "status": period["status"],
        "expected_meters": expected_meters,
        "missing_meter_ids": list(missing),
        "close_due_on": _close_due_on(normalized).isoformat(),
        "closed_at": period["closed_at"].isoformat() if period["closed_at"] else None,
        "closed_by": period["closed_by"],
        "can_close": can_close,
        "blocking_reasons": blocking,
    }
    db.commit()
    response.headers["etag"] = entity_tag(period["version"])
    return payload
