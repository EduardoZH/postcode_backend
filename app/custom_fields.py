"""B07 — typed custom field definitions and per-value versioned records."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator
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
    require_if_none_match,
)
from app.directories import parse_bool_param
from app.metering import equipment_active
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

FIELD_ENTITIES = ("branch", "equipment", "planned_work", "ticket", "reading")
VALUE_TYPES = ("text", "number", "date", "boolean")
WRITER_ROLES = ("E", "M", "Z", "R")

PATCH_FIELD = "PATCH /custom-fields/{id}"
ARCHIVE_FIELD = "POST /custom-fields/{id}/archive"
_FIELD_ACTIONS = (PATCH_FIELD, ARCHIVE_FIELD)

_DECIMAL_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_READ_FIELD_COLUMNS = """
    d.id, d.name, d.entity_type, d.value_type, d.writer_roles, d.archived, d.version,
    CASE d.entity_type
      WHEN 'branch' THEN EXISTS (SELECT 1 FROM offices av WHERE jsonb_exists(av.custom, d.id))
      WHEN 'equipment' THEN
        EXISTS (SELECT 1 FROM equipment ae WHERE jsonb_exists(ae.custom, d.id))
      WHEN 'reading' THEN
        EXISTS (SELECT 1 FROM readings ar WHERE jsonb_exists(ar.custom, d.id))
      ELSE false END AS has_values
"""
_LOCK_FIELD_COLUMNS = """
    id, name, entity_type, value_type, writer_roles, archived, version
"""


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def clean_writer_roles(value: list[str]) -> list[str]:
    """At least one business role; duplicates collapse in first-seen order."""
    if not value:
        raise ValueError("At least one writer role is required")
    if any(role not in WRITER_ROLES for role in value):
        raise ValueError("Writer roles must be E, M, Z or R")
    return list(dict.fromkeys(value))


def validate_field_value(value_type: str, value: Any) -> Any:
    """Enforce FieldValue: JSON boolean, string, YYYY-MM-DD or OpenAPI Decimal."""
    if value_type == "boolean":
        if type(value) is not bool:
            raise _err(422, "VALIDATION_ERROR")
        return value
    if value_type == "text":
        if not isinstance(value, str):
            raise _err(422, "VALIDATION_ERROR")
        return value
    if value_type == "date":
        if not isinstance(value, str):
            raise _err(422, "VALIDATION_ERROR")
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise _err(422, "VALIDATION_ERROR") from None
        if parsed.isoformat() != value:
            raise _err(422, "VALIDATION_ERROR")
        return value
    if not isinstance(value, str) or not _DECIMAL_RE.fullmatch(value):
        raise _err(422, "VALIDATION_ERROR")
    if not Decimal(value).is_finite():
        raise _err(422, "VALIDATION_ERROR")
    return value


def _field_payload(row: Any, context: dict) -> dict:
    archived = bool(row["archived"])
    editable = context.get("role") == "A" and not archived
    return {
        "id": row["id"],
        "version": row["version"],
        "allowed_actions": list(_FIELD_ACTIONS) if editable else [],
        "name": row["name"],
        "entity_type": row["entity_type"],
        "value_type": row["value_type"],
        "writer_roles": list(row["writer_roles"]),
        "archived": archived,
        "has_values": bool(row["has_values"]),
    }


def _authorize_admin(context: dict) -> None:
    if context.get("role") != "A":
        raise _err(403, "FORBIDDEN")


_PARENT_SPECS = {
    "branch": {
        "table": "offices",
        "id_column": "office_id",
        "audit_entity_type": "office_custom_value",
    },
    "equipment": {
        "table": "equipment",
        "id_column": "id",
        "audit_entity_type": "equipment_custom_value",
    },
    "reading": {
        "table": "readings",
        "id_column": "reading_id",
        "audit_entity_type": "reading_custom_value",
        "extra_filter": " AND p.status = 'active'",
        "update_filter": " AND status = 'active'",
        "updated_at": False,
    },
}


def _has_any_value(db: Session, entity_type: str, field_id: str) -> bool:
    """Whether any parent of this entity type stores the definition."""
    if entity_type == "branch":
        source = "offices"
    elif entity_type == "equipment":
        source = "equipment"
    elif entity_type == "reading":
        source = "readings"
    else:
        return False
    return bool(
        db.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {source} p "
                "WHERE jsonb_exists(p.custom, CAST(:field_id AS text)))"
            ),
            {"field_id": field_id},
        )
    )


def _lock_definition(db: Session, field_id: str) -> Any:
    """Lock the definition row before any state decision that depends on stored values."""
    return (
        db.execute(
            text(
                f"SELECT {_LOCK_FIELD_COLUMNS} FROM custom_field_definitions "
                "WHERE id = :id FOR UPDATE"
            ),
            {"id": field_id},
        )
        .mappings()
        .first()
    )


def _scoped_office(db: Session, context: dict, office_id: str, *, lock: bool) -> dict:
    """Resolve an office inside the business context; hidden and absent IDs match."""
    predicate, params = office_scope_predicate(context, alias="o")
    statement = (
        f"SELECT o.office_id, o.status FROM offices o "
        f"WHERE {predicate} AND o.office_id = :office_id"
    )
    if lock:
        statement += " FOR UPDATE OF o"
    row = db.execute(text(statement), {**params, "office_id": office_id}).mappings().first()
    if row is None:
        raise _err(404, "NOT_FOUND")
    return dict(row)


def _load_parent(
    db: Session, context: dict, entity_type: str, parent_id: str, *, lock: bool
) -> dict:
    """Load a branch or equipment parent with its current value map and activity.

    Locks are taken in the command order from DATABASE.md: the office first, then the
    equipment row itself.
    """
    if entity_type == "branch":
        office = _scoped_office(db, context, parent_id, lock=lock)
        custom = db.scalar(
            text("SELECT custom FROM offices WHERE office_id = :id"), {"id": parent_id}
        )
        return {
            "entity_type": entity_type,
            "parent_id": parent_id,
            "custom": custom or {},
            "office_id": office["office_id"],
            "active": office["status"] == "active",
            "inactive_code": "BRANCH_INACTIVE",
        }
    if entity_type == "reading":
        resolved = db.execute(
            text("""
                SELECT reading_id FROM readings
                WHERE id = :id OR reading_id = :id
                ORDER BY (status = 'active') DESC, revision_no DESC LIMIT 1
            """),
            {"id": parent_id},
        ).scalar_one_or_none()
        if resolved is None:
            raise _err(404, "NOT_FOUND")
        record = (
            db.execute(
                text("""
                    SELECT r.id, r.meter_id, r.author_id, r.reading_date, r.is_baseline,
                           r.is_final, r.custom, m.office_id, e.valid_from, e.valid_to
                    FROM readings r
                    JOIN meters m ON m.meter_id = r.meter_id
                    JOIN equipment e ON e.id = r.meter_id
                    WHERE r.reading_id = :logical AND r.status = 'active'
                """),
                {"logical": resolved},
            )
            .mappings()
            .first()
        )
        if record is None:
            raise _err(404, "NOT_FOUND")
        office = _scoped_office(db, context, record["office_id"], lock=lock)
        if lock:
            locked = (
                db.execute(
                    text("""
                        SELECT id, author_id, is_baseline, is_final FROM readings
                        WHERE reading_id = :logical AND status = 'active' FOR UPDATE
                    """),
                    {"logical": resolved},
                )
                .mappings()
                .first()
            )
            if locked is None or locked["id"] != record["id"]:
                raise _err(404, "NOT_FOUND")
            if locked["author_id"] != context["actor_id"]:
                raise _err(403, "FORBIDDEN")
            if locked["is_baseline"] or locked["is_final"]:
                raise _err(409, "INVALID_TRANSITION")
        period = db.scalar(
            text("""
                SELECT status FROM reading_periods
                WHERE office_id = :office_id AND month = :month
            """),
            {"office_id": record["office_id"], "month": record["reading_date"].replace(day=1)},
        )
        business_date = session_business_date(context.get("demo", False))
        office_active = office["status"] == "active"
        equipment_current = equipment_active(
            record["valid_from"], record["valid_to"], business_date
        )
        editable = (
            office_active
            and equipment_current
            and period != "closed"
            and not record["is_baseline"]
            and not record["is_final"]
            and record["author_id"] == context["actor_id"]
        )
        return {
            "entity_type": entity_type,
            "parent_id": resolved,
            "custom": record["custom"] or {},
            "office_id": office["office_id"],
            "active": editable,
            "inactive_code": (
                "BRANCH_INACTIVE"
                if not office_active
                else "EQUIPMENT_INACTIVE"
                if not equipment_current
                else "PERIOD_CLOSED"
            ),
        }
    if entity_type != "equipment":
        raise _err(404, "NOT_FOUND")
    # Resolve the office without locking the equipment row, so the office is always
    # locked first (DATABASE.md order: office, equipment, definition).
    record = db.execute(
        text("SELECT office_id FROM equipment WHERE id = :id"), {"id": parent_id}
    ).first()
    if record is None:
        raise _err(404, "NOT_FOUND")
    office = _scoped_office(db, context, record[0], lock=lock)
    statement = "SELECT office_id, custom, valid_from, valid_to FROM equipment WHERE id = :id"
    if lock:
        statement += " FOR UPDATE"
    equipment = db.execute(text(statement), {"id": parent_id}).mappings().first()
    # Under the lock the card must still belong to the office whose scope was verified.
    # A vanished or moved card is indistinguishable from a foreign ID.
    if equipment is None or equipment["office_id"] != office["office_id"]:
        raise _err(404, "NOT_FOUND")
    business_date = session_business_date(context.get("demo", False))
    current = equipment_active(equipment["valid_from"], equipment["valid_to"], business_date)
    office_active = office["status"] == "active"
    return {
        "entity_type": entity_type,
        "parent_id": parent_id,
        "custom": equipment["custom"] or {},
        "office_id": office["office_id"],
        "active": office_active and current,
        "inactive_code": "BRANCH_INACTIVE" if not office_active else "EQUIPMENT_INACTIVE",
    }


def _read_parent_and_values(
    db: Session, context: dict, entity_type: str, parent_id: str
) -> list[Any]:
    """Resolve the visible parent and read its field values in one SQL snapshot.

    Scope, office status, equipment validity and every stored value come from the same
    statement, so a move or scope change committed concurrently cannot be observed
    half-way. There is no second query that could use a stale office ID or skip the
    scope check. An empty result means the parent is absent, deleted, hidden or moved
    outside the active scope; callers turn it into the same 404.
    """
    predicate, params = office_scope_predicate(context, alias="o")
    if entity_type == "branch":
        parent_sql = f"""
            SELECT o.custom, o.status AS office_status,
                   NULL::date AS valid_from, NULL::date AS valid_to
            FROM offices o
            WHERE o.office_id = :parent_id AND {predicate}
        """
    else:
        parent_sql = f"""
            SELECT e.custom, o.status AS office_status, e.valid_from, e.valid_to
            FROM equipment e
            JOIN offices o ON o.office_id = e.office_id
            WHERE e.id = :parent_id AND {predicate}
        """
    return (
        db.execute(
            text(f"""
                WITH parent AS ({parent_sql})
                SELECT {_READ_FIELD_COLUMNS},
                       parent.office_status, parent.valid_from, parent.valid_to,
                       (parent.custom -> d.id) AS stored
                FROM parent
                LEFT JOIN custom_field_definitions d
                  ON d.entity_type = :entity_type
                 AND (NOT d.archived OR jsonb_exists(parent.custom, d.id))
                ORDER BY d.id
            """),
            {**params, "parent_id": parent_id, "entity_type": entity_type},
        )
        .mappings()
        .all()
    )


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class FieldCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    entity_type: str
    value_type: str
    writer_roles: list[str]
    reason: str

    @field_validator("name", "reason")
    @classmethod
    def nonempty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("entity_type")
    @classmethod
    def known_entity(cls, value: str) -> str:
        if value not in FIELD_ENTITIES:
            raise ValueError("Unknown entity type")
        return value

    @field_validator("value_type")
    @classmethod
    def known_value_type(cls, value: str) -> str:
        if value not in VALUE_TYPES:
            raise ValueError("Unknown value type")
        return value

    @field_validator("writer_roles")
    @classmethod
    def valid_writer_roles(cls, value: list[str]) -> list[str]:
        return clean_writer_roles(value)


class FieldPatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    entity_type: str | None = None
    value_type: str | None = None
    writer_roles: list[str] | None = None
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("name")
    @classmethod
    def nonempty_name(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("entity_type")
    @classmethod
    def known_entity(cls, value: str | None) -> str | None:
        if value is None or value not in FIELD_ENTITIES:
            raise ValueError("Unknown entity type")
        return value

    @field_validator("value_type")
    @classmethod
    def known_value_type(cls, value: str | None) -> str | None:
        if value is None or value not in VALUE_TYPES:
            raise ValueError("Unknown value type")
        return value

    @field_validator("writer_roles")
    @classmethod
    def valid_writer_roles(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            raise ValueError("Writer roles cannot be null")
        return clean_writer_roles(value)


class ArchiveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value


class CustomValueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Any
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value


# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------


@router.get("/custom-fields")
def get_custom_fields(
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    entity_type: str | None = Query(None),
    include_archived: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if entity_type is not None and entity_type not in FIELD_ENTITIES:
        raise _err(400, "BAD_REQUEST")
    page_size = _parse_limit(limit)
    after = _decode_cursor(cursor)
    show_archived = parse_bool_param(include_archived) is True
    rows = (
        db.execute(
            text(f"""
                SELECT {_READ_FIELD_COLUMNS} FROM custom_field_definitions d
                WHERE (CAST(:entity AS text) IS NULL OR d.entity_type = :entity)
                  AND (CAST(:show_archived AS boolean) OR NOT d.archived)
                  AND (CAST(:after AS text) IS NULL OR d.id > :after)
                ORDER BY d.id LIMIT :n
            """),
            {
                "entity": entity_type,
                "show_archived": show_archived,
                "after": after,
                "n": page_size + 1,
            },
        )
        .mappings()
        .all()
    )
    items = [_field_payload(row, context) for row in rows[:page_size]]
    return {
        "items": items,
        "next_cursor": _encode_cursor(items[-1]["id"]) if len(rows) > page_size else None,
    }


@router.post("/custom-fields", status_code=201)
def post_custom_field(
    body: FieldCreateInput,
    request: Request,
    response: Response,
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    _authorize_admin(context)
    key = parse_idempotency_key(idempotency_key)
    fp = fingerprint("POST", "/api/v1/custom-fields", body.model_dump())
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _cmd() -> CommandResponse:
        field_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        db.execute(
            text("""
                INSERT INTO custom_field_definitions(
                  id, name, entity_type, value_type, writer_roles, created_at, updated_at)
                VALUES (:id, :name, :entity, :value_type, CAST(:roles AS jsonb), :now, :now)
            """),
            {
                "id": field_id,
                "name": body.name,
                "entity": body.entity_type,
                "value_type": body.value_type,
                "roles": json.dumps(body.writer_roles),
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
            entity_type="custom_field_definition",
            entity_id=field_id,
            reason=body.reason,
            after=body.model_dump(exclude={"reason"}),
        )
        row = (
            db.execute(
                text(
                    f"SELECT {_READ_FIELD_COLUMNS} FROM custom_field_definitions d WHERE d.id = :id"
                ),
                {"id": field_id},
            )
            .mappings()
            .one()
        )
        payload = _field_payload(row, context)
        return CommandResponse(201, payload, {"etag": entity_tag(1)}, payload)

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key,
        request_fingerprint=fp,
        authorize=lambda session: _authorize_admin(context),
        command=_cmd,
    )
    db.commit()
    response.status_code = outcome.status
    for header, value in outcome.headers.items():
        response.headers[header] = value
    return outcome.replay_body


@router.patch("/custom-fields/{id}")
def patch_custom_field(
    id: str,
    body: FieldPatchInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    _authorize_admin(context)
    expected_version = require_if_match(if_match)
    changes = body.model_dump(exclude_unset=True)
    changes.pop("reason", None)
    if any(value is None for value in changes.values()):
        raise _err(422, "VALIDATION_ERROR")

    # The definition row is locked first; stored values are re-read only after the lock.
    row = _lock_definition(db, id)
    if row is None:
        raise _err(404, "NOT_FOUND")
    if row["version"] != expected_version:
        raise _err(412, "VERSION_CONFLICT")
    if row["archived"]:
        raise _err(409, "FIELD_ARCHIVED")

    type_changed = ("entity_type" in changes and changes["entity_type"] != row["entity_type"]) or (
        "value_type" in changes and changes["value_type"] != row["value_type"]
    )
    if type_changed and _has_any_value(db, row["entity_type"], id):
        # Covers the race with a first value inserted before this lock was granted.
        raise _err(409, "FIELD_IN_USE")

    before = {field: row[field] for field in changes}
    set_parts: list[str] = []
    update_params: dict[str, Any] = {}
    for column in ("name", "entity_type", "value_type"):
        if column in changes:
            set_parts.append(f"{column} = :{column}")
            update_params[column] = changes[column]
    if "writer_roles" in changes:
        set_parts.append("writer_roles = CAST(:writer_roles AS jsonb)")
        update_params["writer_roles"] = json.dumps(changes["writer_roles"])
    set_parts.extend(["version = version + 1", "updated_at = :now"])
    db.execute(
        text(f"UPDATE custom_field_definitions SET {', '.join(set_parts)} WHERE id = :id"),
        {**update_params, "now": datetime.now(UTC), "id": id},
    )

    append_audit(
        db,
        actor_id=context["actor_id"],
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=get_request_id(request),
        entity_type="custom_field_definition",
        entity_id=id,
        reason=body.reason,
        before={**before, "version": expected_version},
        after={**changes, "version": expected_version + 1},
    )

    row2 = (
        db.execute(
            text(f"SELECT {_READ_FIELD_COLUMNS} FROM custom_field_definitions d WHERE d.id = :id"),
            {"id": id},
        )
        .mappings()
        .one()
    )
    payload = _field_payload(row2, context)
    db.commit()
    response.headers["etag"] = entity_tag(row2["version"])
    return payload


@router.post("/custom-fields/{id}/archive")
def post_archive_custom_field(
    id: str,
    body: ArchiveInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    _authorize_admin(context)
    expected_version = require_if_match(if_match)
    key = parse_idempotency_key(idempotency_key)
    fp = fingerprint(
        "POST",
        f"/api/v1/custom-fields/{id}/archive",
        body.model_dump(),
        parameters={"if_match": expected_version},
    )
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _cmd() -> CommandResponse:
        row = _lock_definition(db, id)
        if row is None:
            raise _err(404, "NOT_FOUND")
        if row["version"] != expected_version:
            raise _err(412, "VERSION_CONFLICT")
        if row["archived"]:
            raise _err(409, "FIELD_ARCHIVED")
        db.execute(
            text(
                "UPDATE custom_field_definitions SET archived = true, "
                "version = version + 1, updated_at = :now WHERE id = :id"
            ),
            {"now": datetime.now(UTC), "id": id},
        )
        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="custom_field_definition",
            entity_id=id,
            reason=body.reason,
            before={"archived": False, "version": expected_version},
            after={"archived": True, "version": expected_version + 1},
        )
        row2 = (
            db.execute(
                text(
                    f"SELECT {_READ_FIELD_COLUMNS} FROM custom_field_definitions d WHERE d.id = :id"
                ),
                {"id": id},
            )
            .mappings()
            .one()
        )
        payload = _field_payload(row2, context)
        return CommandResponse(200, payload, {"etag": entity_tag(row2["version"])}, payload)

    def _authorize() -> None:
        _authorize_admin(context)
        if (
            db.execute(
                text("SELECT 1 FROM custom_field_definitions WHERE id = :id"), {"id": id}
            ).first()
            is None
        ):
            raise _err(404, "NOT_FOUND")

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key,
        request_fingerprint=fp,
        authorize=lambda session: _authorize(),
        command=_cmd,
    )
    db.commit()
    response.status_code = outcome.status
    for header, value in outcome.headers.items():
        response.headers[header] = value
    return outcome.replay_body


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------


@router.get("/entities/{entity_type}/{id}/custom-values")
def get_custom_values(
    entity_type: str,
    id: str,
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if entity_type not in FIELD_ENTITIES:
        raise _err(400, "BAD_REQUEST")
    if entity_type not in _PARENT_SPECS:
        # reading/planned_work/ticket parents arrive in B11/B15 and are treated as absent.
        raise _err(404, "NOT_FOUND")
    if entity_type == "reading":
        parent = _load_parent(db, context, entity_type, id, lock=False)
        rows = (
            db.execute(
                text(f"""
                    SELECT {_READ_FIELD_COLUMNS}, (p.custom -> d.id) AS stored
                    FROM custom_field_definitions d
                    JOIN readings p ON p.reading_id = :parent_id AND p.status = 'active'
                    WHERE d.entity_type = :entity_type
                      AND (NOT d.archived OR jsonb_exists(p.custom, d.id))
                    ORDER BY d.id
                """),
                {"parent_id": parent["parent_id"], "entity_type": entity_type},
            )
            .mappings()
            .all()
        )
        if not rows:
            raise _err(404, "NOT_FOUND")
        active = parent["active"]
    else:
        rows = _read_parent_and_values(db, context, entity_type, id)
        if not rows:
            raise _err(404, "NOT_FOUND")
        parent = rows[0]
        if entity_type == "equipment":
            business_date = session_business_date(context.get("demo", False))
            active = parent["office_status"] == "active" and equipment_active(
                parent["valid_from"], parent["valid_to"], business_date
            )
        else:
            active = parent["office_status"] == "active"
    items = []
    role = context.get("role")
    for row in rows:
        if row["id"] is None:
            # The parent is visible but no definition is visible on this card.
            continue
        stored = row["stored"] or {}
        can_write = active and not row["archived"] and role in list(row["writer_roles"])
        items.append(
            {
                "field": _field_payload(row, context),
                "value": stored.get("value"),
                "version": stored.get("version"),
                "can_write": can_write,
            }
        )
    return {"items": items}


@router.put("/entities/{entity_type}/{id}/custom-values/{field_id}")
def put_custom_value(
    entity_type: str,
    id: str,
    field_id: str,
    body: CustomValueInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    if_none_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if entity_type not in FIELD_ENTITIES:
        raise _err(400, "BAD_REQUEST")
    if entity_type not in _PARENT_SPECS:
        raise _err(404, "NOT_FOUND")
    if if_match is not None and if_none_match is not None:
        raise _err(400, "BAD_REQUEST")
    create_mode = if_none_match is not None
    if create_mode:
        require_if_none_match(if_none_match)
        expected_version: int | None = None
    elif if_match is not None:
        expected_version = require_if_match(if_match)
    else:
        raise _err(428, "PRECONDITION_REQUIRED")

    # Serialize all writes of this parent (office first, then equipment) before
    # reading its current value map.
    spec = _PARENT_SPECS[entity_type]
    parent = _load_parent(db, context, entity_type, id, lock=True)
    field = _lock_definition(db, field_id)
    if field is None or field["entity_type"] != entity_type:
        raise _err(404, "NOT_FOUND")
    if context.get("role") not in list(field["writer_roles"]):
        raise _err(403, "FORBIDDEN")
    if field["archived"]:
        raise _err(409, "FIELD_ARCHIVED")
    if not parent["active"]:
        raise _err(409, parent["inactive_code"])

    stored = parent["custom"].get(field_id)
    if create_mode:
        if stored is not None:
            raise _err(412, "VERSION_CONFLICT")
        new_version = 1
    else:
        if stored is None or int(stored.get("version", 0)) != expected_version:
            raise _err(412, "VERSION_CONFLICT")
        new_version = expected_version + 1

    value = validate_field_value(field["value_type"], body.value)
    document = json.dumps({"value": value, "version": new_version}, ensure_ascii=False)
    timestamp_sql = ", updated_at = :now" if spec.get("updated_at", True) else ""
    db.execute(
        text(f"""
            UPDATE {spec["table"]} SET custom = COALESCE(custom, '{{}}'::jsonb)
              || jsonb_build_object(CAST(:field_id AS text), CAST(:document AS jsonb))
              {timestamp_sql}
            WHERE {spec["id_column"]} = :parent_id{spec.get("update_filter", "")}
        """),
        {
            "field_id": field_id,
            "document": document,
            "now": datetime.now(UTC),
            "parent_id": parent["parent_id"],
        },
    )
    append_audit(
        db,
        actor_id=context["actor_id"],
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=get_request_id(request),
        entity_type=spec["audit_entity_type"],
        entity_id=id,
        reason=body.reason,
        before={
            "field_id": field_id,
            "value": stored.get("value") if stored is not None else None,
            "version": stored.get("version") if stored is not None else None,
        },
        after={"field_id": field_id, "value": value, "version": new_version},
    )
    db.commit()
    response.headers["etag"] = entity_tag(new_version)
    return {"field_id": field_id, "value": value, "version": new_version}
