"""B11 — equipment cards and channel commands (read for E/M/Z/R, commands for Z)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db, office_scope_predicate, session_business_date
from app.branches import _decode_cursor, _encode_cursor, _err, _parse_limit
from app.commands import (
    CommandResponse,
    append_audit,
    entity_tag,
    execute_idempotently,
    fingerprint,
    parse_idempotency_key,
    require_if_match,
)
from app.metering import lock_resource_for_reference
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

PATCH_EQUIPMENT = "PATCH /equipment/{id}"
REPLACE_EQUIPMENT = "POST /equipment/{id}/replace"
ARCHIVE_EQUIPMENT = "POST /equipment/{id}/archive"
_DECIMAL_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
SERVICE_STATUSES = ("overdue", "due_soon", "normal", "archived")

_EQUIPMENT_SELECT = """
    SELECT e.id, e.office_id, e.kind,
           CASE WHEN m.meter_id IS NULL THEN e.serial ELSE m.serial END AS serial,
           e.valid_from, e.valid_to,
           e.next_service_date, e.previous_meter_id, e.replacement_meter_id,
           e.version, e.custom,
           m.resource, m.unit, m.tariff_band, m.initial_value, m.installed_at,
           o.status AS office_status,
           dk.name AS kind_label,
           dr.name AS resource_label
    FROM equipment e
    JOIN offices o ON o.office_id = e.office_id
    LEFT JOIN meters m ON m.meter_id = e.id
    LEFT JOIN dictionary_items dk ON dk.id = e.kind AND dk.dictionary = 'equipment'
    LEFT JOIN dictionary_items dr ON dr.id = m.resource AND dr.dictionary = 'resource'
"""

_SERVICE_CASE = """
    CASE
      WHEN e.valid_to IS NOT NULL AND e.valid_to < :on_date THEN 'archived'
      WHEN e.next_service_date IS NOT NULL AND e.next_service_date < :on_date THEN 'overdue'
      WHEN e.next_service_date IS NOT NULL AND e.next_service_date <= :on_date + 30
        THEN 'due_soon'
      ELSE 'normal'
    END
"""


def _business_date(context: dict) -> date:
    return session_business_date(context.get("demo", False))


def _service_status(row: dict, on_date: date) -> str:
    if row["valid_to"] is not None and row["valid_to"] < on_date:
        return "archived"
    service = row["next_service_date"]
    if service is not None and service < on_date:
        return "overdue"
    if service is not None and service <= on_date + timedelta(days=30):
        return "due_soon"
    return "normal"


def _equipment_actions(row: dict, context: dict, on_date: date) -> list[str]:
    if context.get("role") != "Z":
        return []
    if row["valid_to"] is not None and row["valid_to"] < on_date:
        return []
    if row["office_status"] != "active":
        return []
    actions = [PATCH_EQUIPMENT]
    if row["resource"] is not None:
        actions.append(REPLACE_EQUIPMENT)
    actions.append(ARCHIVE_EQUIPMENT)
    return actions


def _equipment_payload(row: dict, context: dict, on_date: date) -> dict:
    resource = None
    if row["resource"] is not None:
        resource = {
            "id": row["resource"],
            "label": row["resource_label"] or row["resource"],
        }
    return {
        "id": row["id"],
        "version": row["version"],
        "allowed_actions": _equipment_actions(row, context, on_date),
        "branch_id": row["office_id"],
        "kind": {"id": row["kind"], "label": row["kind_label"] or row["kind"]},
        "serial": row["serial"],
        "resource": resource,
        "unit": row["unit"],
        "tariff_band": row["tariff_band"],
        "valid_from": row["valid_from"].isoformat(),
        "valid_to": row["valid_to"].isoformat() if row["valid_to"] else None,
        "next_service_date": (
            row["next_service_date"].isoformat() if row["next_service_date"] else None
        ),
        "service_status": _service_status(row, on_date),
        "previous_meter_id": row["previous_meter_id"],
        "replacement_meter_id": row["replacement_meter_id"],
    }


def _equipment_row(db: Session, equipment_id: str, context: dict) -> dict:
    predicate, params = office_scope_predicate(context, alias="o")
    row = (
        db.execute(
            text(f"{_EQUIPMENT_SELECT} WHERE e.id = :id AND {predicate}"),
            {**params, "id": equipment_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    return dict(row)


def _lock_equipment(db: Session, equipment_id: str, context: dict) -> dict:
    office_id = db.scalar(
        text("SELECT office_id FROM equipment WHERE id = :id"), {"id": equipment_id}
    )
    if office_id is None:
        raise _err(404, "NOT_FOUND")
    predicate, params = office_scope_predicate(context, alias="o")
    office = (
        db.execute(
            text(f"""
                SELECT o.office_id, o.status FROM offices o
                WHERE o.office_id = :office_id AND {predicate} FOR UPDATE OF o
            """),
            {**params, "office_id": office_id},
        )
        .mappings()
        .first()
    )
    if office is None:
        raise _err(404, "NOT_FOUND")
    row = (
        db.execute(
            text(f"{_EQUIPMENT_SELECT} WHERE e.id = :id FOR UPDATE OF e"),
            {"id": equipment_id},
        )
        .mappings()
        .first()
    )
    if row is None or row["office_id"] != office["office_id"]:
        raise _err(404, "NOT_FOUND")
    return dict(row)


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


def _decimal(value: str) -> Decimal:
    if not _DECIMAL_RE.fullmatch(value):
        raise _err(422, "VALIDATION_ERROR")
    try:
        decimal = Decimal(value)
    except InvalidOperation:
        raise _err(422, "VALIDATION_ERROR") from None
    if not decimal.is_finite():
        raise _err(422, "VALIDATION_ERROR")
    return decimal


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _err(422, "VALIDATION_ERROR") from None


def _validator_decimal(value: str) -> str:
    if not _DECIMAL_RE.fullmatch(value):
        raise ValueError("Must be a decimal string")
    if not Decimal(value).is_finite():
        raise ValueError("Must be finite")
    return value


def _validator_date(value: str) -> str:
    date.fromisoformat(value)
    return value


def _active_channel(db: Session, equipment_id: str) -> dict | None:
    return (
        db.execute(
            text("""
                SELECT meter_id, office_id, resource, unit, tariff_band, initial_value
                FROM meters WHERE meter_id = :id
            """),
            {"id": equipment_id},
        )
        .mappings()
        .first()
    )


def _last_active_reading(db: Session, meter_id: str) -> dict | None:
    return (
        db.execute(
            text("""
                SELECT id, reading_date, value FROM readings
                WHERE meter_id = :meter AND status = 'active'
                ORDER BY reading_date DESC LIMIT 1
            """),
            {"meter": meter_id},
        )
        .mappings()
        .first()
    )


def _insert_technical_reading(
    db: Session,
    *,
    meter_id: str,
    reading_date: date,
    value: Decimal,
    source: str,
    author_id: str,
    baseline: bool,
    final: bool,
) -> tuple[str, str]:
    revision_id, logical_id = str(uuid.uuid4()), str(uuid.uuid4())
    db.execute(
        text("""
            INSERT INTO readings(
              id, reading_id, revision_no, meter_id, reading_date, value, source,
              status, author_id, is_baseline, is_final)
            VALUES (:id, :logical, 1, :meter, :date, :value, :source, 'active',
              :author, :baseline, :final)
        """),
        {
            "id": revision_id,
            "logical": logical_id,
            "meter": meter_id,
            "date": reading_date,
            "value": value,
            "source": source,
            "author": author_id,
            "baseline": baseline,
            "final": final,
        },
    )
    return revision_id, logical_id


class EquipmentCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch_id: str
    kind_id: str
    serial: str
    valid_from: str
    next_service_date: str
    resource_id: str | None = None
    tariff_band: str | None = None
    initial_value: str | None = None
    reason: str

    @field_validator("branch_id", "kind_id", "serial", "reason")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("valid_from", "next_service_date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        return _validator_date(value)

    @field_validator("initial_value")
    @classmethod
    def valid_initial(cls, value: str | None) -> str | None:
        if value is not None:
            _validator_decimal(value)
            if Decimal(value) < 0:
                raise ValueError("Must be non-negative")
        return value

    @field_validator("tariff_band")
    @classmethod
    def band_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Must not be blank")
        return value

    @model_validator(mode="after")
    def channel_initial(self):
        if self.resource_id is not None and self.initial_value is None:
            raise ValueError("initial_value is required for a metering channel")
        if self.resource_id is None and self.initial_value is not None:
            raise ValueError("initial_value is only valid for a metering channel")
        if date.fromisoformat(self.next_service_date) < date.fromisoformat(self.valid_from):
            raise ValueError("next_service_date must not precede valid_from")
        return self


class EquipmentPatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    serial: str | None = None
    next_service_date: str | None = None
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("serial")
    @classmethod
    def nonempty_serial(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("next_service_date")
    @classmethod
    def valid_service(cls, value: str | None) -> str | None:
        if value is not None:
            return _validator_date(value)
        return value


class EquipmentReplaceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on_date: str
    old_final: str
    new_serial: str
    new_initial: str
    new_service_date: str
    reason: str

    @field_validator("new_serial", "reason")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("on_date", "new_service_date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        return _validator_date(value)

    @field_validator("old_final", "new_initial")
    @classmethod
    def nonnegative(cls, value: str) -> str:
        _validator_decimal(value)
        if Decimal(value) < 0:
            raise ValueError("Must be non-negative")
        return value


class EquipmentArchiveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on_date: str
    final_value: str | None = None
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("on_date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        return _validator_date(value)

    @field_validator("final_value")
    @classmethod
    def valid_final(cls, value: str | None) -> str | None:
        if value is not None:
            _validator_decimal(value)
            if Decimal(value) < 0:
                raise ValueError("Must be non-negative")
        return value


@router.get("/equipment")
def get_equipment(
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    branch_id: str | None = Query(None),
    kind_id: str | None = Query(None),
    resource_id: str | None = Query(None),
    service_status: str | None = Query(None),
    on_date: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    page_size = _parse_limit(limit)
    after = _decode_cursor(cursor)
    if service_status is not None and service_status not in SERVICE_STATUSES:
        raise _err(400, "BAD_REQUEST")
    effective = _date(on_date) if on_date is not None else _business_date(context)
    predicate, params = office_scope_predicate(context, alias="o")
    filters = [predicate]
    query_params: dict = {**params, "on_date": effective, "limit": page_size + 1}
    if branch_id is not None:
        filters.append("e.office_id = :branch_id")
        query_params["branch_id"] = branch_id
    if kind_id is not None:
        filters.append("e.kind = :kind_id")
        query_params["kind_id"] = kind_id
    if resource_id is not None:
        filters.append("m.resource = :resource_id")
        query_params["resource_id"] = resource_id
    if after is not None:
        filters.append("e.id > :after")
        query_params["after"] = after
    if service_status is not None:
        filters.append(f"({_SERVICE_CASE}) = :service_status")
        query_params["service_status"] = service_status
    rows = (
        db.execute(
            text(f"""
                {_EQUIPMENT_SELECT}
                WHERE {" AND ".join(filters)}
                ORDER BY e.id
                LIMIT :limit
            """),
            query_params,
        )
        .mappings()
        .all()
    )
    items = [_equipment_payload(dict(row), context, effective) for row in rows[:page_size]]
    return {
        "items": items,
        "next_cursor": _encode_cursor(items[-1]["id"]) if len(rows) > page_size else None,
    }


@router.get("/equipment/{id}")
def get_equipment_id(
    id: str,
    response: Response,
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    row = _equipment_row(db, id, context)
    response.headers["etag"] = entity_tag(row["version"])
    return _equipment_payload(row, context, _business_date(context))


@router.post("/equipment", status_code=201)
def post_equipment(
    body: EquipmentCreateInput,
    request: Request,
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "Z":
        raise _err(403, "FORBIDDEN")
    key = parse_idempotency_key(idempotency_key)
    request_fingerprint = fingerprint("POST", "/api/v1/equipment", body.model_dump(mode="json"))
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _authorize(session: Session) -> None:
        if context.get("role") != "Z":
            raise _err(403, "FORBIDDEN")
        predicate, params = office_scope_predicate(context, alias="o")
        row = session.execute(
            text(f"""
                SELECT o.office_id FROM offices o
                WHERE o.office_id = :office_id AND {predicate}
            """),
            {**params, "office_id": body.branch_id},
        ).first()
        if row is None:
            raise _err(404, "NOT_FOUND")

    def _cmd() -> CommandResponse:
        predicate, params = office_scope_predicate(context, alias="o")
        office = (
            db.execute(
                text(f"""
                    SELECT o.office_id, o.status FROM offices o
                    WHERE o.office_id = :office_id AND {predicate}
                    FOR UPDATE OF o
                """),
                {**params, "office_id": body.branch_id},
            )
            .mappings()
            .first()
        )
        if office is None:
            raise _err(404, "NOT_FOUND")
        if office["status"] != "active":
            raise _err(409, "BRANCH_INACTIVE")
        kind = db.scalar(
            text("""
                SELECT name FROM dictionary_items
                WHERE id = :id AND dictionary = 'equipment' AND NOT archived
            """),
            {"id": body.kind_id},
        )
        if kind is None:
            raise _err(422, "VALIDATION_ERROR")
        equipment_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        valid_from = _date(body.valid_from)
        if valid_from > _business_date(context):
            raise _err(422, "VALIDATION_ERROR")
        db.execute(
            text("""
                INSERT INTO equipment(
                  id, office_id, kind, serial, valid_from, next_service_date,
                  version, created_at, updated_at)
                VALUES (:id, :office, :kind, :serial, :valid_from, :next_service,
                  1, :now, :now)
            """),
            {
                "id": equipment_id,
                "office": body.branch_id,
                "kind": body.kind_id,
                "serial": body.serial,
                "valid_from": valid_from,
                "next_service": _date(body.next_service_date),
                "now": now,
            },
        )
        initial_reading_id = None
        if body.resource_id is not None:
            resource = (
                db.execute(
                    text("""
                        SELECT id, unit, tariff_bands, archived FROM dictionary_items
                        WHERE id = :id AND dictionary = 'resource'
                    """),
                    {"id": body.resource_id},
                )
                .mappings()
                .first()
            )
            if resource is None or resource["archived"]:
                raise _err(422, "VALIDATION_ERROR")
            band = body.tariff_band or "default"
            lock_resource_for_reference(
                db, resource=body.resource_id, unit=resource["unit"], tariff_band=band
            )
            initial = _decimal(body.initial_value)
            db.execute(
                text("""
                    INSERT INTO meters(
                      meter_id, office_id, resource, unit, serial, installed_at,
                      initial_value, tariff_band, created_at)
                    VALUES (:id, :office, :resource, :unit, :serial, :installed,
                      :initial, :band, :now)
                """),
                {
                    "id": equipment_id,
                    "office": body.branch_id,
                    "resource": body.resource_id,
                    "unit": resource["unit"],
                    "serial": body.serial,
                    "installed": valid_from,
                    "initial": initial,
                    "band": band,
                    "now": now,
                },
            )
            initial_reading_id, _logical = _insert_technical_reading(
                db,
                meter_id=equipment_id,
                reading_date=valid_from,
                value=initial,
                source="commission",
                author_id=actor_id,
                baseline=True,
                final=False,
            )
        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="equipment",
            entity_id=equipment_id,
            reason=body.reason,
            after={
                "branch_id": body.branch_id,
                "kind_id": body.kind_id,
                "serial": body.serial,
                "valid_from": body.valid_from,
                "resource_id": body.resource_id,
                "tariff_band": body.tariff_band,
                "initial_value": body.initial_value,
            },
        )
        row = _equipment_row(db, equipment_id, context)
        payload = {
            "equipment": _equipment_payload(row, context, _business_date(context)),
        }
        if initial_reading_id is not None:
            payload["initial_reading_id"] = initial_reading_id
        return CommandResponse(201, payload, {"etag": entity_tag(1)}, payload)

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


@router.patch("/equipment/{id}")
def patch_equipment(
    id: str,
    body: EquipmentPatchInput,
    request: Request,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "Z":
        raise _err(403, "FORBIDDEN")
    expected = require_if_match(if_match)
    row = _lock_equipment(db, id, context)
    if row["version"] != expected:
        raise _err(412, "VERSION_CONFLICT")
    if row["office_status"] != "active":
        raise _err(409, "BRANCH_INACTIVE")
    if row["valid_to"] is not None and row["valid_to"] < _business_date(context):
        raise _err(409, "EQUIPMENT_INACTIVE")
    # DATABASE.md keeps serial, installed_at and initial_value of a channel in meters.
    # The card projection reads meters for a channel and equipment for other cards, so
    # this command writes the same source column.
    channel = _active_channel(db, id)
    updates: dict = {}
    serial_value: str | None = None
    if body.serial is not None:
        if channel is None:
            updates["serial"] = body.serial
        else:
            serial_value = body.serial
    if body.next_service_date is not None:
        service = _date(body.next_service_date)
        if service < row["valid_from"]:
            raise _err(422, "VALIDATION_ERROR")
        updates["next_service_date"] = service
    if not updates and serial_value is None:
        raise _err(422, "VALIDATION_ERROR")
    before = {
        field: value.isoformat() if isinstance(value, date) else value
        for field, value in ((field, row[field]) for field in updates)
    }
    after_values = {
        field: value.isoformat() if isinstance(value, date) else value
        for field, value in updates.items()
    }
    if serial_value is not None:
        before["serial"] = row["serial"]
        after_values["serial"] = serial_value
        db.execute(
            text("UPDATE meters SET serial = :serial WHERE meter_id = :id"),
            {"serial": serial_value, "id": id},
        )
    db.execute(
        text(f"""
            UPDATE equipment SET {", ".join(f"{field} = :{field}" for field in updates)}
              {"," if updates else ""} version = version + 1, updated_at = :now
            WHERE id = :id
        """),
        {**updates, "now": datetime.now(UTC), "id": id},
    )
    append_audit(
        db,
        actor_id=context["actor_id"],
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=get_request_id(request),
        entity_type="equipment",
        entity_id=id,
        reason=body.reason,
        before={**before, "version": expected},
        after={**after_values, "version": expected + 1},
    )
    row2 = _equipment_row(db, id, context)
    db.commit()
    return _equipment_payload(row2, context, _business_date(context))


@router.post("/equipment/{id}/replace")
def replace_equipment(
    id: str,
    body: EquipmentReplaceInput,
    request: Request,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "Z":
        raise _err(403, "FORBIDDEN")
    expected = require_if_match(if_match)
    key = parse_idempotency_key(idempotency_key)
    request_fingerprint = fingerprint(
        "POST",
        f"/api/v1/equipment/{id}/replace",
        body.model_dump(mode="json"),
        parameters={"if_match": expected},
    )
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _authorize(session: Session) -> None:
        if context.get("role") != "Z":
            raise _err(403, "FORBIDDEN")
        _equipment_row(session, id, context)

    def _cmd() -> CommandResponse:
        old = _lock_equipment(db, id, context)
        if old["version"] != expected:
            raise _err(412, "VERSION_CONFLICT")
        if old["office_status"] != "active":
            raise _err(409, "BRANCH_INACTIVE")
        channel = _active_channel(db, id)
        if channel is None or old["valid_to"] is not None:
            raise _err(409, "INVALID_TRANSITION")
        on_date = _date(body.on_date)
        if on_date > _business_date(context) or on_date < old["valid_from"]:
            raise _err(422, "VALIDATION_ERROR")
        if _period_closed(db, old["office_id"], on_date):
            raise _err(409, "PERIOD_CLOSED")
        last = _last_active_reading(db, id)
        if last is not None and last["reading_date"] >= on_date:
            raise _err(409, "INVALID_TRANSITION")
        old_final = _decimal(body.old_final)
        # The final point closes the last interval. Its predecessor is the previous
        # active reading, or the channel's initial_value when the series has none.
        previous_value = last["value"] if last is not None else channel["initial_value"]
        if old_final < previous_value:
            raise _err(422, "VALIDATION_ERROR")
        new_initial = _decimal(body.new_initial)
        new_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        if _date(body.new_service_date) < on_date:
            raise _err(422, "VALIDATION_ERROR")
        db.execute(
            text("""
                INSERT INTO equipment(
                  id, office_id, kind, serial, valid_from, next_service_date,
                  previous_meter_id, version, created_at, updated_at)
                VALUES (:id, :office, :kind, :serial, :valid_from, :next_service,
                  :previous, 1, :now, :now)
            """),
            {
                "id": new_id,
                "office": old["office_id"],
                "kind": old["kind"],
                "serial": body.new_serial,
                "valid_from": on_date,
                "next_service": _date(body.new_service_date),
                "previous": id,
                "now": now,
            },
        )
        db.execute(
            text("""
                INSERT INTO meters(
                  meter_id, office_id, resource, unit, serial, installed_at,
                  initial_value, tariff_band, created_at)
                VALUES (:id, :office, :resource, :unit, :serial, :installed,
                  :initial, :band, :now)
            """),
            {
                "id": new_id,
                "office": old["office_id"],
                "resource": channel["resource"],
                "unit": channel["unit"],
                "serial": body.new_serial,
                "installed": on_date,
                "initial": new_initial,
                "band": channel["tariff_band"],
                "now": now,
            },
        )
        db.execute(
            text("""
                UPDATE equipment SET valid_to = :on_date, replacement_meter_id = :new,
                  version = version + 1, updated_at = :now WHERE id = :old
            """),
            {"on_date": on_date, "new": new_id, "now": now, "old": id},
        )
        final_id, _ = _insert_technical_reading(
            db,
            meter_id=id,
            reading_date=on_date,
            value=old_final,
            source="retire",
            author_id=actor_id,
            baseline=False,
            final=True,
        )
        initial_id, _ = _insert_technical_reading(
            db,
            meter_id=new_id,
            reading_date=on_date,
            value=new_initial,
            source="commission",
            author_id=actor_id,
            baseline=True,
            final=False,
        )
        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="equipment",
            entity_id=id,
            reason=body.reason,
            before={"version": expected, "valid_to": None},
            after={
                "valid_to": on_date.isoformat(),
                "replacement_meter_id": new_id,
                "final_reading_id": final_id,
                "version": expected + 1,
            },
        )
        new_row = _equipment_row(db, new_id, context)
        old_row = _equipment_row(db, id, context)
        payload = {
            "old_equipment": _equipment_payload(old_row, context, _business_date(context)),
            "new_equipment": _equipment_payload(new_row, context, _business_date(context)),
            "final_reading_id": final_id,
            "initial_reading_id": initial_id,
        }
        return CommandResponse(200, payload, {"etag": entity_tag(expected + 1)}, payload)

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


@router.post("/equipment/{id}/archive")
def archive_equipment(
    id: str,
    body: EquipmentArchiveInput,
    request: Request,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "Z":
        raise _err(403, "FORBIDDEN")
    expected = require_if_match(if_match)
    key = parse_idempotency_key(idempotency_key)
    request_fingerprint = fingerprint(
        "POST",
        f"/api/v1/equipment/{id}/archive",
        body.model_dump(mode="json"),
        parameters={"if_match": expected},
    )
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _authorize(session: Session) -> None:
        if context.get("role") != "Z":
            raise _err(403, "FORBIDDEN")
        _equipment_row(session, id, context)

    def _cmd() -> CommandResponse:
        old = _lock_equipment(db, id, context)
        if old["version"] != expected:
            raise _err(412, "VERSION_CONFLICT")
        if old["office_status"] != "active":
            raise _err(409, "BRANCH_INACTIVE")
        if old["valid_to"] is not None:
            raise _err(409, "INVALID_TRANSITION")
        on_date = _date(body.on_date)
        if on_date > _business_date(context) or on_date < old["valid_from"]:
            raise _err(422, "VALIDATION_ERROR")
        if _period_closed(db, old["office_id"], on_date):
            raise _err(409, "PERIOD_CLOSED")
        channel = _active_channel(db, id)
        final_id = None
        if channel is not None:
            if body.final_value is None:
                raise _err(422, "VALIDATION_ERROR")
            final_value = _decimal(body.final_value)
            last = _last_active_reading(db, id)
            if last is not None and last["reading_date"] >= on_date:
                raise _err(409, "INVALID_TRANSITION")
            # The same cumulative lower bound as POST/PATCH and the replacement
            # preview: the previous active reading, or meters.initial_value.
            previous_value = last["value"] if last is not None else channel["initial_value"]
            if final_value < previous_value:
                raise _err(422, "VALIDATION_ERROR")
            final_id, _ = _insert_technical_reading(
                db,
                meter_id=id,
                reading_date=on_date,
                value=final_value,
                source="retire",
                author_id=actor_id,
                baseline=False,
                final=True,
            )
        db.execute(
            text("""
                UPDATE equipment SET valid_to = :on_date, version = version + 1,
                  updated_at = :now WHERE id = :id
            """),
            {"on_date": on_date, "now": datetime.now(UTC), "id": id},
        )
        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="equipment",
            entity_id=id,
            reason=body.reason,
            before={"version": expected, "valid_to": None},
            after={
                "valid_to": on_date.isoformat(),
                "final_reading_id": final_id,
                "version": expected + 1,
            },
        )
        row = _equipment_row(db, id, context)
        payload = {
            "equipment": _equipment_payload(row, context, _business_date(context)),
        }
        if final_id is not None:
            payload["final_reading_id"] = final_id
        return CommandResponse(200, payload, {"etag": entity_tag(expected + 1)}, payload)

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
