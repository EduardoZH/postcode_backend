"""B11 — manual readings, revisions, validation and the reading journal."""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db, office_scope_predicate, session_business_date
from app.attendance import parse_month
from app.branches import _decode_cursor, _encode_cursor, _err, _parse_limit
from app.commands import (
    CommandResponse,
    append_audit,
    execute_idempotently,
    fingerprint,
    parse_idempotency_key,
    require_if_match,
)
from app.directories import parse_bool_param
from app.files import bind_attachment
from app.metering import active_tariff
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

PATCH_READING = "PATCH /readings/{id}"
_DECIMAL_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_SOURCE_TO_API = {"synthetic": "demo"}
# Temporary unapproved thresholds. No approved source fixes the date-gap length or
# the anomaly factor yet (B11-R1 open question); keep them as explicit constants until
# the technical lead confirms or replaces the values.
_GAP_DAYS = 35
_ANOMALY_FACTOR = 3
_ANOMALY_MIN_HISTORY = 3
_PURPOSE_ROLES = {
    "manual": frozenset({"E"}),
    "edit": frozenset({"E"}),
    "import": frozenset({"M", "Z"}),
    "replacement": frozenset({"Z"}),
    "correction": frozenset({"M"}),
}

_READING_SELECT = """
    SELECT r.id, r.reading_id, r.revision_no, r.supersedes_id, r.meter_id,
           r.reading_date, r.value, r.source, r.status, r.author_id, r.photo_id,
           r.is_baseline, r.is_final, r.custom, r.created_at,
           m.office_id, m.resource, m.unit, m.tariff_band, m.initial_value,
           o.status AS office_status,
           u.full_name AS author_label,
           vi.previous_value, vi.consumption, vi.tariff_price,
           vi.tariff_version_id, vi.cost_rub,
           cur.status AS period_status,
           nxt.status AS next_period_status
    FROM readings r
    JOIN meters m ON m.meter_id = r.meter_id
    JOIN offices o ON o.office_id = m.office_id
    JOIN users u ON u.id = r.author_id
    LEFT JOIN v_consumption_intervals vi
      ON vi.reading_id = r.reading_id AND vi.revision_no = r.revision_no
    LEFT JOIN reading_periods cur
      ON cur.office_id = m.office_id
     AND cur.month = date_trunc('month', r.reading_date)::date
    LEFT JOIN LATERAL (
      SELECT r2.reading_date AS following_date
      FROM readings r2
      WHERE r2.meter_id = r.meter_id AND r2.status = 'active'
        AND r2.reading_date > r.reading_date
      ORDER BY r2.reading_date
      LIMIT 1
    ) nx ON true
    LEFT JOIN reading_periods nxt
      ON nxt.office_id = m.office_id
     AND nxt.month = date_trunc('month', nx.following_date)::date
"""


def _business_date(context: dict) -> date:
    return session_business_date(context.get("demo", False))


def _decimal(value: str) -> Decimal:
    if not _DECIMAL_RE.fullmatch(value):
        raise _err(422, "VALIDATION_ERROR")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise _err(422, "VALIDATION_ERROR") from None
    if not parsed.is_finite():
        raise _err(422, "VALIDATION_ERROR")
    return parsed


def _validator_decimal(value: str) -> str:
    if not _DECIMAL_RE.fullmatch(value) or not Decimal(value).is_finite():
        raise ValueError("Must be a finite decimal string")
    return value


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _err(422, "VALIDATION_ERROR") from None


def _validator_date(value: str) -> str:
    date.fromisoformat(value)
    return value


def _decimal_str(value: Any) -> str | None:
    return None if value is None else format(value, "f")


def _period_closed(db: Session, office_id: str, month: date) -> bool:
    return (
        db.scalar(
            text("""
                SELECT status FROM reading_periods
                WHERE office_id = :office_id AND month = :month
            """),
            {"office_id": office_id, "month": month.replace(day=1)},
        )
        == "closed"
    )


def _can_edit(row: dict, context: dict, business: date) -> bool:
    if context.get("role") != "E":
        return False
    if row["author_id"] != context["actor_id"]:
        return False
    if row["is_baseline"] or row["is_final"]:
        return False
    if row["office_status"] != "active":
        return False
    if row["reading_date"] > business:
        return False
    # The command guards both the current month and the month of the next active
    # reading, whose interval changes with this value.
    if row.get("period_status") == "closed":
        return False
    return row.get("next_period_status") != "closed"


def _reading_payload(db: Session, row: dict, context: dict, business: date | None = None) -> dict:
    effective = business or _business_date(context)
    actions: list[str] = [PATCH_READING] if _can_edit(row, context, effective) else []
    source = _SOURCE_TO_API.get(row["source"], row["source"])
    return {
        "id": row["id"],
        "version": row["revision_no"],
        "allowed_actions": actions,
        "branch_id": row["office_id"],
        "meter_id": row["meter_id"],
        "resource_id": row["resource"],
        "unit": row["unit"],
        "reading_date": row["reading_date"].isoformat(),
        "value": _decimal_str(row["value"]),
        "previous_value": _decimal_str(row["previous_value"]),
        "consumption": _decimal_str(row["consumption"]),
        "tariff": _decimal_str(row["tariff_price"]),
        "tariff_version_id": row["tariff_version_id"],
        "cost_rub": _decimal_str(row["cost_rub"]),
        "author": {"id": row["author_id"], "label": row["author_label"]},
        "source": source,
        "photo_id": row["photo_id"],
        "warnings": [],
        "is_baseline": row["is_baseline"],
        "is_final": row["is_final"],
    }


def _reading_record(db: Session, context: dict, key: str, *, agent: str = "o") -> dict:
    """Resolve one logical reading by revision id or stable id inside the scope.

    A superseded revision id first resolves to its logical reading, and the active
    revision of that reading is returned. Identifiers handed out before an edit keep
    addressing the same card instead of a stale history row.
    """
    predicate, params = office_scope_predicate(context, alias=agent)
    logical = db.scalar(
        text(f"""
            SELECT r.reading_id
            FROM readings r
            JOIN meters m ON m.meter_id = r.meter_id
            JOIN offices o ON o.office_id = m.office_id
            WHERE (r.id = :key OR r.reading_id = :key) AND {predicate}
            ORDER BY (r.status = 'active') DESC, r.revision_no DESC
            LIMIT 1
        """),
        {**params, "key": key},
    )
    if logical is None:
        raise _err(404, "NOT_FOUND")
    row = (
        db.execute(
            text(f"""
                SELECT r.id, r.reading_id, r.revision_no, r.meter_id, r.reading_date,
                       r.status, r.is_baseline, r.is_final, r.author_id, m.office_id
                FROM readings r
                JOIN meters m ON m.meter_id = r.meter_id
                JOIN offices o ON o.office_id = m.office_id
                WHERE r.reading_id = :logical AND r.status = 'active' AND {predicate}
            """),
            {**params, "logical": logical},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    return dict(row)


def _reading_row(
    db: Session,
    context: dict,
    *,
    revision_id: str | None = None,
    logical_id: str | None = None,
) -> dict:
    """Read the active revision addressed by a revision id or the stable reading id.

    An already superseded revision id keeps resolving to the same logical reading, so
    identifiers handed out before an edit remain readable.
    """
    key = revision_id if revision_id is not None else logical_id
    record = _reading_record(db, context, key)
    predicate, params = office_scope_predicate(context, alias="o")
    row = (
        db.execute(
            text(f"""
                {_READING_SELECT}
                WHERE r.reading_id = :logical AND r.status = 'active' AND {predicate}
            """),
            {**params, "logical": record["reading_id"]},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    return dict(row)


def _lock_reading(db: Session, context: dict, revision_id: str) -> dict:
    """Lock the office first, then the active reading, and re-read both under the lock.

    The requested id may be a stable reading id or an already superseded revision id.
    Both resolve to the currently active revision so a stale conditional version yields
    ``412`` instead of a misleading missing-card ``404``.
    """
    initial = _reading_record(db, context, revision_id)
    predicate, params = office_scope_predicate(context, alias="o")
    office = db.execute(
        text(f"""
            SELECT 1 FROM offices o
            WHERE o.office_id = :office_id AND {predicate} FOR UPDATE OF o
        """),
        {**params, "office_id": initial["office_id"]},
    ).first()
    if office is None:
        raise _err(404, "NOT_FOUND")
    row = (
        db.execute(
            text(f"""
                {_READING_SELECT}
                WHERE r.reading_id = :logical AND r.status = 'active' AND {predicate}
                FOR UPDATE OF r
            """),
            {**params, "logical": initial["reading_id"]},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    return dict(row)


def _revisions(db: Session, context: dict, logical_id: str) -> list[dict]:
    predicate, params = office_scope_predicate(context, alias="o")
    rows = (
        db.execute(
            text(f"""
                SELECT r.id, r.revision_no, r.value, r.author_id, r.created_at
                FROM readings r
                JOIN meters m ON m.meter_id = r.meter_id
                JOIN offices o ON o.office_id = m.office_id
                WHERE r.reading_id = :id AND {predicate}
                ORDER BY r.revision_no
            """),
            {**params, "id": logical_id},
        )
        .mappings()
        .all()
    )
    result = []
    previous: Decimal | None = None
    for row in rows:
        if row["revision_no"] == 1:
            previous = row["value"]
            continue
        audit = (
            db.execute(
                text("""
                    SELECT reason, request_id FROM audit_events
                    WHERE entity_type = 'reading' AND entity_id = :id
                    ORDER BY occurred_at DESC LIMIT 1
                """),
                {"id": row["id"]},
            )
            .mappings()
            .first()
        )
        result.append(
            {
                "at": row["created_at"].isoformat(),
                "actor_id": row["author_id"],
                "old_value": _decimal_str(previous),
                "new_value": _decimal_str(row["value"]),
                "reason": audit["reason"] if audit else "",
                **({"request_id": audit["request_id"]} if audit else {}),
            }
        )
        previous = row["value"]
    return result


class ReadingCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch_id: str
    meter_id: str
    reading_date: str
    value: str
    photo_id: str | None = None
    acknowledged_warnings: list[str] = Field(default_factory=list)

    @field_validator("branch_id", "meter_id")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("reading_date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        return _validator_date(value)

    @field_validator("value")
    @classmethod
    def valid_value(cls, value: str) -> str:
        return _validator_decimal(value)

    @field_validator("acknowledged_warnings")
    @classmethod
    def warning_codes(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("Warning codes must not be blank")
        return list(dict.fromkeys(value))


class ReadingPatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str
    photo_id: str | None = None
    reason: str
    acknowledged_warnings: list[str] = Field(default_factory=list)

    @field_validator("value")
    @classmethod
    def valid_value(cls, value: str) -> str:
        return _validator_decimal(value)

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("acknowledged_warnings")
    @classmethod
    def warning_codes(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("Warning codes must not be blank")
        return list(dict.fromkeys(value))


class ReadingValidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch_id: str
    meter_id: str
    reading_date: str
    value: str
    existing_reading_id: str | None = None
    purpose: str

    @field_validator("branch_id", "meter_id")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("reading_date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        return _validator_date(value)

    @field_validator("value")
    @classmethod
    def valid_value(cls, value: str) -> str:
        return _validator_decimal(value)

    @field_validator("purpose")
    @classmethod
    def known_purpose(cls, value: str) -> str:
        if value not in _PURPOSE_ROLES:
            raise ValueError("Unknown purpose")
        return value


def _previous_next(
    db: Session,
    meter_id: str,
    reading_date: date,
    *,
    exclude_revision_id: str | None = None,
) -> tuple[dict | None, dict | None]:
    previous = (
        db.execute(
            text("""
                SELECT id, reading_id, reading_date, value FROM readings
                WHERE meter_id = :meter AND status = 'active' AND reading_date < :date
                  AND (CAST(:exclude AS text) IS NULL OR id <> CAST(:exclude AS text))
                ORDER BY reading_date DESC LIMIT 1
            """),
            {"meter": meter_id, "date": reading_date, "exclude": exclude_revision_id},
        )
        .mappings()
        .first()
    )
    following = (
        db.execute(
            text("""
                SELECT id, reading_id, reading_date, value FROM readings
                WHERE meter_id = :meter AND status = 'active' AND reading_date > :date
                  AND (CAST(:exclude AS text) IS NULL OR id <> CAST(:exclude AS text))
                ORDER BY reading_date ASC LIMIT 1
            """),
            {"meter": meter_id, "date": reading_date, "exclude": exclude_revision_id},
        )
        .mappings()
        .first()
    )
    return (
        dict(previous) if previous is not None else None,
        dict(following) if following is not None else None,
    )


def _issue(field: str, code: str, message: str) -> dict:
    return {"field": field, "code": code, "message": message}


def _warning(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _target_reading(
    db: Session,
    context: dict,
    *,
    branch_id: str,
    meter_id: str,
    reading_date: date,
    purpose: str,
    existing_reading_id: str | None,
) -> dict | None:
    """Resolve the versioned target of an edit/correction preview.

    The preview obeys the same scope, identity and authorship rules as the command it
    models. A foreign or missing id is indistinguishable from an absent card.
    """
    if purpose not in {"edit", "correction"}:
        return None
    if existing_reading_id is None:
        raise _err(422, "VALIDATION_ERROR")
    existing = _reading_record(db, context, existing_reading_id)
    if (
        existing["office_id"] != branch_id
        or existing["meter_id"] != meter_id
        or existing["reading_date"] != reading_date
    ):
        # A versioned command cannot move the reading to another channel or date.
        raise _err(422, "VALIDATION_ERROR")
    if existing["status"] != "active":
        # The active revision of the logical reading is the only editable target.
        raise _err(412, "VERSION_CONFLICT")
    if purpose == "edit" and existing["author_id"] != context["actor_id"]:
        raise _err(403, "FORBIDDEN")
    return existing


def _validate(
    db: Session,
    context: dict,
    *,
    branch_id: str,
    meter_id: str,
    reading_date: date,
    value: Decimal,
    purpose: str,
    existing_reading_id: str | None = None,
) -> dict:
    errors: list[dict] = []
    warnings: list[dict] = []
    if purpose not in _PURPOSE_ROLES:
        raise _err(422, "VALIDATION_ERROR")
    if context.get("role") not in _PURPOSE_ROLES[purpose]:
        raise _err(403, "FORBIDDEN")

    predicate, params = office_scope_predicate(context, alias="o")
    branch = (
        db.execute(
            text(f"""
                SELECT o.office_id, o.status, o.region_code FROM offices o
                WHERE o.office_id = :branch_id AND {predicate}
            """),
            {**params, "branch_id": branch_id},
        )
        .mappings()
        .first()
    )
    if branch is None:
        raise _err(404, "NOT_FOUND")
    meter = (
        db.execute(
            text("""
                SELECT m.meter_id, m.office_id, m.resource, m.unit, m.tariff_band,
                       m.initial_value, e.valid_from, e.valid_to
                FROM meters m JOIN equipment e ON e.id = m.meter_id
                WHERE m.meter_id = :meter_id AND m.office_id = :branch_id
            """),
            {"meter_id": meter_id, "branch_id": branch_id},
        )
        .mappings()
        .first()
    )
    if meter is None:
        raise _err(404, "NOT_FOUND")
    if branch["status"] != "active":
        errors.append(_issue("branch_id", "BRANCH_INACTIVE", "The branch is not active."))
    existing = _target_reading(
        db,
        context,
        branch_id=branch_id,
        meter_id=meter_id,
        reading_date=reading_date,
        purpose=purpose,
        existing_reading_id=existing_reading_id,
    )
    if existing is not None and (existing["is_baseline"] or existing["is_final"]):
        errors.append(
            _issue(
                "existing_reading_id",
                "INVALID_TRANSITION",
                "Technical baseline and final readings are protected separately.",
            )
        )
    business = _business_date(context)
    if reading_date > business:
        errors.append(
            _issue("reading_date", "FUTURE_DATE", "The reading date cannot be in the future.")
        )
    if not (
        meter["valid_from"] <= reading_date
        and (meter["valid_to"] is None or meter["valid_to"] >= reading_date)
    ):
        errors.append(
            _issue(
                "meter_id",
                "EQUIPMENT_INACTIVE",
                "The channel is not active on the reading date.",
            )
        )
    exclude = existing["id"] if existing is not None else None
    if purpose == "replacement":
        # The replacement command ends the old series on the boundary date, so no
        # active reading may exist on or after it, and a retired card is not replaced.
        if meter["valid_to"] is not None:
            errors.append(
                _issue(
                    "meter_id",
                    "INVALID_TRANSITION",
                    "The channel is already retired.",
                )
            )
        later = db.scalar(
            text("""
                SELECT 1 FROM readings
                WHERE meter_id = :meter AND status = 'active' AND reading_date >= :date
            """),
            {"meter": meter_id, "date": reading_date},
        )
        if later is not None:
            errors.append(
                _issue(
                    "reading_date",
                    "INVALID_TRANSITION",
                    "The channel already has an active reading on or after the replacement date.",
                )
            )
    previous, following = _previous_next(db, meter_id, reading_date, exclude_revision_id=exclude)
    if purpose == "correction":
        # A correction request of M targets a closed interval: the current interval or
        # the nearest following one. With both periods open the command does not apply.
        current_closed = _period_closed(db, branch_id, reading_date)
        next_closed = following is not None and _period_closed(
            db, branch_id, following["reading_date"]
        )
        if not current_closed and not next_closed:
            errors.append(
                _issue(
                    "reading_date",
                    "PERIOD_OPEN",
                    "A correction requires a closed current or following interval.",
                )
            )
    else:
        checked: set[date] = set()
        for target in (reading_date, following["reading_date"] if following else None):
            if target is None or target.replace(day=1) in checked:
                continue
            checked.add(target.replace(day=1))
            if _period_closed(db, branch_id, target):
                errors.append(
                    _issue(
                        "reading_date",
                        "PERIOD_CLOSED",
                        "The period is closed.",
                    )
                )
    duplicate = db.scalar(
        text("""
            SELECT id FROM readings
            WHERE meter_id = :meter AND reading_date = :date AND status = 'active'
              AND (CAST(:exclude AS text) IS NULL OR id <> CAST(:exclude AS text))
        """),
        {"meter": meter_id, "date": reading_date, "exclude": exclude},
    )
    if duplicate is not None:
        errors.append(
            _issue(
                "reading_date",
                "DUPLICATE",
                "An active reading already exists for this channel and date.",
            )
        )
    if value < 0:
        errors.append(_issue("value", "NEGATIVE_VALUE", "The cumulative value cannot be negative."))
    previous_value = previous["value"] if previous is not None else meter["initial_value"]
    consumption = value - previous_value
    if value < previous_value:
        # Cumulative counters never move backwards. A correction may lower the
        # corrected reading relative to its old value, but the proposed value must
        # still respect both cumulative boundaries.
        errors.append(
            _issue(
                "value",
                "VALUE_DECREASE",
                "The cumulative value cannot be lower than the previous reading "
                "or the channel's initial value.",
            )
        )
    if following is not None and value > following["value"]:
        errors.append(
            _issue(
                "value",
                "VALUE_ABOVE_NEXT",
                "The value cannot exceed the following active reading.",
            )
        )
    if purpose in {"manual", "edit", "import"} and previous is not None:
        if (reading_date - previous["reading_date"]).days > _GAP_DAYS:
            warnings.append(
                _warning(
                    "DATE_GAP",
                    f"More than {_GAP_DAYS} days passed since the previous reading.",
                )
            )
        history = (
            db.execute(
                text("""
                    SELECT value FROM readings
                    WHERE meter_id = :meter AND status = 'active'
                      AND reading_date < :date
                      AND (CAST(:exclude AS text) IS NULL OR id <> CAST(:exclude AS text))
                    ORDER BY reading_date DESC LIMIT 4
                """),
                {"meter": meter_id, "date": reading_date, "exclude": exclude},
            )
            .scalars()
            .all()
        )
        if len(history) >= _ANOMALY_MIN_HISTORY + 1:
            ordered = list(reversed(history))
            diffs = [ordered[i + 1] - ordered[i] for i in range(len(ordered) - 1)]
            positive = [item for item in diffs if item > 0]
            if positive:
                average = sum(positive) / len(positive)
                if consumption > average * _ANOMALY_FACTOR:
                    warnings.append(
                        _warning(
                            "ANOMALOUS_JUMP",
                            "Consumption is much higher than recent intervals.",
                        )
                    )
    tariff = active_tariff(
        db,
        region_code=branch["region_code"],
        resource=meter["resource"],
        on_date=reading_date,
        tariff_band=meter["tariff_band"],
    )
    expected_cost = None
    if tariff is not None:
        expected_cost = (consumption * tariff["price"]).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    return {
        "valid": not errors,
        "warnings": warnings,
        "errors": errors,
        "previous_value": previous_value,
        "next_value": following["value"] if following is not None else None,
        "expected_cost_rub": expected_cost,
        "meter": dict(meter),
        "branch": dict(branch),
    }


def _check_acknowledged(warnings: list[dict], acknowledged: list[str]) -> None:
    missing = [warning["code"] for warning in warnings if warning["code"] not in acknowledged]
    if missing:
        from fastapi import HTTPException

        raise HTTPException(
            422,
            detail="READING_WARNING",
            headers={"X-Error-Code": "READING_WARNING"},
        )


@router.get("/readings")
def get_readings(
    branch_id: str = Query(...),
    month: str = Query(...),
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    meter_id: str | None = Query(None),
    own_only: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    normalized = parse_month(month)
    page_size = _parse_limit(limit)
    only_own = parse_bool_param(own_only) is True
    after = _decode_cursor(cursor)
    predicate, params = office_scope_predicate(context, alias="o")
    visible_branch = db.scalar(
        text(f"""
            SELECT 1 FROM offices o
            WHERE o.office_id = :branch_id AND {predicate}
        """),
        {**params, "branch_id": branch_id},
    )
    if visible_branch is None:
        raise _err(404, "NOT_FOUND")
    # The journal shows one row per logical reading: the active revision. Technical
    # baseline/final rows stay visible because they are active too.
    filters = ["m.office_id = :branch_id", predicate, "r.status = 'active'"]
    query_params: dict = {
        **params,
        "branch_id": branch_id,
        "start": normalized,
        "following": (
            None
            if normalized == date(9999, 12, 1)
            else (
                date(normalized.year + 1, 1, 1)
                if normalized.month == 12
                else date(normalized.year, normalized.month + 1, 1)
            )
        ),
        "limit": page_size + 1,
    }
    if meter_id is not None:
        filters.append("r.meter_id = :meter_id")
        query_params["meter_id"] = meter_id
    if only_own:
        filters.append("r.author_id = :actor_id")
        query_params["actor_id"] = context["actor_id"]
    if after is not None:
        try:
            after_date, after_id = after.split("|", 1)
            query_params["after_date"] = date.fromisoformat(after_date)
            query_params["after_id"] = after_id
        except ValueError:
            raise _err(400, "BAD_REQUEST") from None
        filters.append("(r.reading_date, r.id) > (:after_date, :after_id)")
    rows = (
        db.execute(
            text(f"""
                {_READING_SELECT}
                WHERE {" AND ".join(filters)}
                  AND r.reading_date >= :start
                  AND (CAST(:following AS date) IS NULL OR r.reading_date < :following)
                ORDER BY r.reading_date, r.id
                LIMIT :limit
            """),
            query_params,
        )
        .mappings()
        .all()
    )
    business = _business_date(context)
    items = [_reading_payload(db, dict(row), context, business) for row in rows[:page_size]]
    next_cursor = None
    if len(rows) > page_size and items:
        last = rows[page_size - 1]
        next_cursor = _encode_cursor(f"{last['reading_date'].isoformat()}|{last['id']}")
    return {"items": items, "next_cursor": next_cursor}


@router.get("/readings/{id}")
def get_reading(
    id: str,
    response: Response,
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    record = _reading_record(db, context, id)
    # Every reading command serializes on the office row. Holding a shared lock from
    # the scope check through the card and history queries keeps the card, its
    # revisions, the ETag and the scope decision in one consistent pre- or post-edit
    # snapshot; a concurrent PATCH cannot commit between those statements.
    predicate, params = office_scope_predicate(context, alias="o")
    locked = db.execute(
        text(f"""
            SELECT 1 FROM offices o
            WHERE o.office_id = :office_id AND {predicate}
            FOR SHARE OF o
        """),
        {**params, "office_id": record["office_id"]},
    ).first()
    if locked is None:
        raise _err(404, "NOT_FOUND")
    row = _reading_row(db, context, logical_id=record["reading_id"])
    payload = _reading_payload(db, row, context)
    payload["revisions"] = _revisions(db, context, row["reading_id"])
    response.headers["etag"] = f'"{row["revision_no"]}"'
    return payload


@router.post("/readings", status_code=201)
def post_reading(
    body: ReadingCreateInput,
    request: Request,
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "E":
        raise _err(403, "FORBIDDEN")
    key = parse_idempotency_key(idempotency_key)
    request_fingerprint = fingerprint("POST", "/api/v1/readings", body.model_dump(mode="json"))
    actor_id = context["actor_id"]
    request_id = get_request_id(request)
    reading_date = _date(body.reading_date)
    value = _decimal(body.value)

    def _authorize(session: Session) -> None:
        if context.get("role") != "E":
            raise _err(403, "FORBIDDEN")
        predicate, params = office_scope_predicate(context, alias="o")
        row = session.execute(
            text(f"""
                SELECT 1 FROM offices o
                WHERE o.office_id = :branch_id AND {predicate}
            """),
            {**params, "branch_id": body.branch_id},
        ).first()
        if row is None:
            raise _err(404, "NOT_FOUND")

    def _cmd() -> CommandResponse:
        predicate, params = office_scope_predicate(context, alias="o")
        office = (
            db.execute(
                text(f"""
                    SELECT o.office_id, o.status FROM offices o
                    WHERE o.office_id = :branch_id AND {predicate}
                    FOR UPDATE OF o
                """),
                {**params, "branch_id": body.branch_id},
            )
            .mappings()
            .first()
        )
        if office is None:
            raise _err(404, "NOT_FOUND")
        if office["status"] != "active":
            raise _err(409, "BRANCH_INACTIVE")
        result = _validate(
            db,
            context,
            branch_id=body.branch_id,
            meter_id=body.meter_id,
            reading_date=reading_date,
            value=value,
            purpose="manual",
        )
        if not result["valid"]:
            codes = {error["code"] for error in result["errors"]}
            for code in ("PERIOD_CLOSED", "DUPLICATE"):
                if code in codes:
                    raise _err(409, code)
            raise _err(422, "VALIDATION_ERROR")
        _check_acknowledged(result["warnings"], body.acknowledged_warnings)

        revision_id, logical_id = str(uuid.uuid4()), str(uuid.uuid4())
        if body.photo_id is not None:
            bind_attachment(
                db,
                context,
                attachment_id=body.photo_id,
                purpose="reading_photo",
                office_id=body.branch_id,
                parent_type="reading",
                parent_id=logical_id,
            )
        db.execute(
            text("""
                INSERT INTO readings(
                  id, reading_id, revision_no, meter_id, reading_date, value, source,
                  status, author_id, photo_id, is_baseline, is_final)
                VALUES (:id, :logical, 1, :meter, :date, :value, 'manual', 'active',
                  :author, :photo, false, false)
            """),
            {
                "id": revision_id,
                "logical": logical_id,
                "meter": body.meter_id,
                "date": reading_date,
                "value": value,
                "author": actor_id,
                "photo": body.photo_id,
            },
        )
        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="reading",
            entity_id=revision_id,
            reason="manual reading",
            after={
                "branch_id": body.branch_id,
                "meter_id": body.meter_id,
                "reading_date": body.reading_date,
                "value": body.value,
                "photo_id": body.photo_id,
                "warnings": [warning["code"] for warning in result["warnings"]],
            },
        )
        row = _reading_row(db, context, revision_id=revision_id)
        payload = _reading_payload(db, row, context)
        return CommandResponse(201, payload, {"etag": '"1"'}, payload)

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


@router.patch("/readings/{id}")
def patch_reading(
    id: str,
    body: ReadingPatchInput,
    request: Request,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "E":
        raise _err(403, "FORBIDDEN")
    expected = require_if_match(if_match)
    value = _decimal(body.value)
    row = _lock_reading(db, context, id)
    if row["revision_no"] != expected:
        raise _err(412, "VERSION_CONFLICT")
    if row["author_id"] != context["actor_id"]:
        raise _err(403, "FORBIDDEN")
    if row["is_baseline"] or row["is_final"]:
        raise _err(409, "INVALID_TRANSITION")
    # The shared validation re-checks the branch state, both affected periods and the
    # neighbour boundaries under the office lock; the command maps its codes to the
    # statuses of the versioned route.
    result = _validate(
        db,
        context,
        branch_id=row["office_id"],
        meter_id=row["meter_id"],
        reading_date=row["reading_date"],
        value=value,
        purpose="edit",
        existing_reading_id=row["id"],
    )
    if not result["valid"]:
        codes = {error["code"] for error in result["errors"]}
        for code in ("PERIOD_CLOSED", "BRANCH_INACTIVE", "INVALID_TRANSITION"):
            if code in codes:
                raise _err(409, code)
        raise _err(422, "VALIDATION_ERROR")
    _check_acknowledged(result["warnings"], body.acknowledged_warnings)

    revision_id = str(uuid.uuid4())
    if body.photo_id is not None:
        bind_attachment(
            db,
            context,
            attachment_id=body.photo_id,
            purpose="reading_photo",
            office_id=row["office_id"],
            parent_type="reading",
            parent_id=row["reading_id"],
        )
        photo_id = body.photo_id
    else:
        photo_id = row["photo_id"]
    db.execute(
        text("UPDATE readings SET status = 'superseded' WHERE id = :id"),
        {"id": row["id"]},
    )
    db.execute(
        text("""
            INSERT INTO readings(
              id, reading_id, revision_no, supersedes_id, meter_id, reading_date,
              value, source, status, author_id, photo_id, is_baseline, is_final, custom)
            VALUES (:id, :logical, :revision, :supersedes, :meter, :date, :value,
              :source, 'active', :author, :photo, false, false, CAST(:custom AS jsonb))
        """),
        {
            "id": revision_id,
            "logical": row["reading_id"],
            "revision": expected + 1,
            "supersedes": row["id"],
            "meter": row["meter_id"],
            "date": row["reading_date"],
            "value": value,
            "source": row["source"],
            "author": context["actor_id"],
            "photo": photo_id,
            "custom": json.dumps(row["custom"]),
        },
    )
    append_audit(
        db,
        actor_id=context["actor_id"],
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=get_request_id(request),
        entity_type="reading",
        entity_id=revision_id,
        reason=body.reason,
        before={"revision_no": expected, "value": _decimal_str(row["value"])},
        after={
            "revision_no": expected + 1,
            "value": body.value,
            "photo_id": photo_id,
            "warnings": [warning["code"] for warning in result["warnings"]],
        },
    )
    new_row = _reading_row(db, context, revision_id=revision_id)
    payload = _reading_payload(db, new_row, context)
    db.commit()
    return payload


@router.post("/readings/validate")
def validate_reading(
    body: ReadingValidateInput,
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    result = _validate(
        db,
        context,
        branch_id=body.branch_id,
        meter_id=body.meter_id,
        reading_date=_date(body.reading_date),
        value=_decimal(body.value),
        purpose=body.purpose,
        existing_reading_id=body.existing_reading_id,
    )
    return {
        "valid": result["valid"],
        "warnings": result["warnings"],
        "errors": result["errors"],
        "previous_value": _decimal_str(result["previous_value"]),
        "next_value": _decimal_str(result["next_value"]),
        "expected_cost_rub": _decimal_str(result["expected_cost_rub"]),
    }
