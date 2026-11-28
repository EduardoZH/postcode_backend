"""B06 — OPS registry endpoints: branches CRUD, close, merge."""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.access import (
    cookie_context,
    get_db,
    office_scope_predicate,
    scoped_office_lookup,
    session_business_date,
    valid_region_id,
)
from app.commands import (
    CommandResponse,
    append_audit,
    entity_tag,
    execute_idempotently,
    fingerprint,
    parse_idempotency_key,
    require_if_match,
)
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

_DECIMAL_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_CURSOR_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PUBLIC_REPLAY_INTEGER_FIELDS = frozenset(
    {("contact", "token_count"), ("opening_hours", "token_count")}
)
PATCH_BRANCH = "PATCH /branches/{id}"
CREATE_READING = "POST /readings"
CLOSE_BRANCH = "POST /branches/{id}/close"
MERGE_BRANCH = "POST /branches/{id}/merge"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _err(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail=code, headers={"X-Error-Code": code})


def _decimal_str(value: Any) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _parse_limit(limit_str: str, max_val: int = 200) -> int:
    try:
        n = int(limit_str)
    except (TypeError, ValueError):
        raise _err(400, "BAD_REQUEST") from None
    if not 1 <= n <= max_val:
        raise _err(400, "BAD_REQUEST")
    return n


def _encode_cursor(ident: str) -> str:
    return base64.urlsafe_b64encode(ident.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str | None) -> str | None:
    if cursor is None:
        return None
    try:
        if not _CURSOR_RE.fullmatch(cursor):
            raise ValueError
        ident = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        if "\x00" in ident or _encode_cursor(ident) != cursor:
            raise ValueError
    except (ValueError, binascii.Error):
        raise _err(400, "BAD_REQUEST") from None
    return ident


def _ref(id_: Any, label: Any) -> dict:
    return {"id": str(id_), "label": str(label)} if id_ is not None else {"id": "", "label": ""}


def _fetch_passport(db: Session, office_id: str, as_of: date) -> dict | None:
    """Return the approved passport effective on the requested date."""
    row = (
        db.execute(
            text("""
            SELECT id, office_id, valid_from, area_m2, floors, ceiling_h,
                   wall_material, windows_type, heating_type, has_weather_control,
                   approval_id, version
            FROM passport_versions
            WHERE office_id = :oid AND status = 'approved' AND valid_from <= :as_of
            ORDER BY valid_from DESC LIMIT 1
        """),
            {"oid": office_id, "as_of": as_of},
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return {
        "id": row["id"],
        "version": row["version"],
        "allowed_actions": [],
        "branch_id": row["office_id"],
        "approval_id": row["approval_id"],
        "effective_from": row["valid_from"].isoformat() if row["valid_from"] else None,
        "area_m2": _decimal_str(row["area_m2"]),
        "floors": row["floors"],
        "ceiling_height_m": _decimal_str(row["ceiling_h"]),
        "heating_type": row["heating_type"],
        "wall_material": row["wall_material"],
        "windows_type": row["windows_type"],
        "has_weather_control": row["has_weather_control"],
    }


def _fetch_responsibles(db: Session, office_id: str) -> dict:
    """Return {reading_owner, cleaning_owner, visit_owner} Ref or None."""
    rows = (
        db.execute(
            text("""
                SELECT r.duty, r.user_id, u.full_name
                FROM office_responsibles r
                JOIN users u ON u.id = r.user_id
                WHERE r.office_id = :oid
            """),
            {"oid": office_id},
        )
        .mappings()
        .all()
    )
    result: dict = {"reading_owner": None, "cleaning_owner": None, "visit_owner": None}
    for row in rows:
        key = f"{row['duty']}_owner"
        result[key] = {"id": row["user_id"], "label": row["full_name"]}
    return result


def _branch_summary(row: Any, role: str | None = None) -> dict:
    """Build BranchSummary from a query row."""
    empty_ref = {"id": "", "label": ""}
    region_label = row["region_label"] or str(row["region_code"])
    return {
        "id": row["office_id"],
        "version": row["version"],
        "allowed_actions": _branch_actions(row, role),
        "code": row["code"],
        "address": row["address"],
        "region": {"id": str(row["region_code"]), "label": region_label},
        "zone": _ref(row["zone_id"], row["zone_label"]) if row["zone_id"] else empty_ref,
        "organization": (
            _ref(row["organization_id"], row["org_label"]) if row["organization_id"] else empty_ref
        ),
        "type": (
            _ref(row["type_id"], row["type_label"] or row["type_id"])
            if row["type_id"]
            else empty_ref
        ),
        "energy_class": None,  # D15: null until ML methodology approved
        "status": row["status"],
    }


def _branch_actions(row: Any, role: str | None = None) -> list[str]:
    """Canonical allowed_actions for a branch based on status."""
    status = row["status"]
    actions = []
    if status == "active":
        if role == "R":
            actions.extend([CLOSE_BRANCH, MERGE_BRANCH, PATCH_BRANCH])
        elif role == "M":
            actions.append(PATCH_BRANCH)
        elif role == "E":
            # Manual input is available only for an active branch in the employee's
            # own scope; closed and merged branches expose no action.
            actions.append(CREATE_READING)
    return actions


def _branch_full(db: Session, row: Any, context: dict, as_of: date | None = None) -> dict:
    office_id = row["office_id"]
    effective_date = as_of or session_business_date(context.get("demo", False))
    return {
        **_branch_summary(row, context["role"]),
        "opening_hours": row["opening_hours"],
        "contact": row["contact"],
        **_fetch_responsibles(db, office_id),
        "photo_id": row["photo_id"],
        "passport": _fetch_passport(db, office_id, effective_date),
        "merged_into_id": row["merged_into_id"],
    }


_BRANCH_SELECT = """
    SELECT o.office_id, o.code, o.address, o.region_code, o.city_id,
           o.organization_id, o.zone_id, o.type_id,
           o.opening_hours, o.contact, o.photo_id, o.merged_into_id,
           o.status, o.version,
           COALESCE(r.name, o.region_code::text) AS region_label,
           org.name AS org_label,
           sz.name AS zone_label,
           dti.name AS type_label
    FROM offices o
    LEFT JOIN organizations org ON org.id = o.organization_id
    LEFT JOIN service_zones sz ON sz.id = o.zone_id
    LEFT JOIN regions r ON r.region_code = o.region_code
    LEFT JOIN dictionary_items dti ON dti.id = o.type_id AND dti.dictionary = 'type'
"""


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class PassportInputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effective_from: str
    area_m2: str
    floors: StrictInt
    ceiling_height_m: str
    heating_type: str
    wall_material: str
    windows_type: str
    has_weather_control: StrictBool

    @field_validator("area_m2", "ceiling_height_m")
    @classmethod
    def valid_decimal(cls, v: str) -> str:
        if not _DECIMAL_RE.fullmatch(v) or Decimal(v) <= 0:
            raise ValueError("Must be a positive decimal string")
        return v

    @field_validator("effective_from")
    @classmethod
    def valid_date(cls, v: str) -> str:
        try:
            date.fromisoformat(v)
        except ValueError:
            raise ValueError("Must be ISO date") from None
        if date.fromisoformat(v).isoformat() != v:
            raise ValueError("Must be YYYY-MM-DD")
        return v

    @field_validator("floors")
    @classmethod
    def positive_floors(cls, v: int) -> int:
        if not 1 <= v <= 2147483647:
            raise ValueError("Must be a positive PostgreSQL integer")
        return v


class CreateBranchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str
    address: str
    region_id: str
    zone_id: str
    organization_id: str
    type_id: str
    initial_passport: PassportInputModel
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Must not be blank")
        return v

    @field_validator("code", "address")
    @classmethod
    def nonempty_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Must not be blank")
        return v


class PatchBranchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    opening_hours: Any = None
    contact: Any = None
    reading_owner_id: str | None = None
    cleaning_owner_id: str | None = None
    visit_owner_id: str | None = None
    photo_id: str | None = None
    address: str | None = None
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Must not be blank")
        return v

    @field_validator("address", "reading_owner_id", "cleaning_owner_id", "visit_owner_id")
    @classmethod
    def nonempty_id_or_address(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            raise ValueError("Must not be blank")
        return v

    @field_validator("photo_id")
    @classmethod
    def optional_photo_id(cls, v: str | None) -> str | None:
        """Explicit null detaches the current photo; a non-empty ID binds a new one."""
        if v is not None and not v.strip():
            raise ValueError("Must not be blank")
        return v


class CloseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Must not be blank")
        return v


class MergeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_branch_id: str
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Must not be blank")
        return v


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/branches")
def get_branches(
    request: Request,
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    q: str | None = Query(None),
    branch_id: str | None = Query(None),
    region_id: str | None = Query(None),
    type_id: str | None = Query(None),
    energy_class: str | None = Query(None),
    status: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    page_size = _parse_limit(limit)
    cursor = _decode_cursor(cursor)

    if (status is not None and status not in ("active", "closed", "merged")) or (
        region_id is not None and not valid_region_id(region_id)
    ):
        raise _err(400, "BAD_REQUEST")

    predicate, params = office_scope_predicate(context, alias="o")

    filters = f"WHERE {predicate}"
    if branch_id is not None:
        filters += " AND o.office_id = :filter_branch_id"
        params = {**params, "filter_branch_id": branch_id}
    if region_id is not None:
        filters += " AND o.region_code = :filter_region_id"
        params = {**params, "filter_region_id": int(region_id)}
    if type_id is not None:
        filters += " AND o.type_id = :filter_type_id"
        params = {**params, "filter_type_id": type_id}
    if status is not None:
        filters += " AND o.status = :filter_status"
        params = {**params, "filter_status": status}
    if energy_class is not None:
        filters += " AND FALSE"
    if q is not None:
        filters += " AND (o.code ILIKE :q OR o.address ILIKE :q)"
        params = {**params, "q": f"%{q}%"}
    if cursor is not None:
        filters += " AND o.office_id > :cursor"
        params = {**params, "cursor": cursor}

    rows = (
        db.execute(
            text(f"{_BRANCH_SELECT} {filters} ORDER BY o.office_id LIMIT :n"),
            {**params, "n": page_size + 1},
        )
        .mappings()
        .all()
    )

    role = context.get("role")
    items = [_branch_summary(r, role=role) for r in rows[:page_size]]
    next_cursor = _encode_cursor(items[-1]["id"]) if len(rows) > page_size else None
    return {"items": items, "next_cursor": next_cursor}


@router.post("/branches", status_code=201)
def post_branches(
    body: CreateBranchInput,
    request: Request,
    response: Response,
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "R":
        raise _err(403, "FORBIDDEN")

    if not valid_region_id(body.region_id):
        raise _err(422, "VALIDATION_ERROR")

    # Check R has scope over this region before reserving idempotency
    if context.get("scope_kind") == "region":
        if str(context.get("scope_id")) != body.region_id:
            raise _err(403, "FORBIDDEN")
    elif context.get("scope_kind") != "network":
        raise _err(403, "FORBIDDEN")

    key = parse_idempotency_key(idempotency_key)
    fp = fingerprint("POST", "/api/v1/branches", body.model_dump())
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _cmd() -> CommandResponse:
        region_code = int(body.region_id)

        reg = (
            db.execute(
                text("SELECT region_code FROM regions WHERE region_code = :rc"),
                {"rc": region_code},
            )
            .mappings()
            .first()
        )
        if reg is None:
            raise _err(422, "VALIDATION_ERROR")

        # Validate zone and org exist
        org = (
            db.execute(
                text("SELECT id, name FROM organizations WHERE id = :id"),
                {"id": body.organization_id},
            )
            .mappings()
            .first()
        )
        if org is None:
            raise _err(422, "VALIDATION_ERROR")

        zone = (
            db.execute(
                text("SELECT id, name FROM service_zones WHERE id = :id"),
                {"id": body.zone_id},
            )
            .mappings()
            .first()
        )
        if zone is None:
            raise _err(422, "VALIDATION_ERROR")

        # B07: a new office type must be a current (not archived) catalogue entry.
        # FOR SHARE serializes this check with POST .../entries/{id}/archive, which
        # takes FOR UPDATE on the same row: either the archive commits first and no
        # row is returned here, or the office insertion commits first and the archive
        # keeps the stored reference.
        type_row = db.execute(
            text(
                "SELECT 1 FROM dictionary_items "
                "WHERE id = :id AND dictionary = 'type' AND NOT archived FOR SHARE"
            ),
            {"id": body.type_id},
        ).first()
        if type_row is None:
            raise _err(422, "VALIDATION_ERROR")

        # Check code uniqueness
        existing = db.execute(
            text("SELECT office_id FROM offices WHERE code = :code"),
            {"code": body.code},
        ).scalar_one_or_none()
        if existing is not None:
            raise _err(409, "DUPLICATE")

        office_id = str(uuid.uuid4())
        passport_id = str(uuid.uuid4())
        now = datetime.now(UTC)

        # Validate passport dates
        try:
            eff_from = date.fromisoformat(body.initial_passport.effective_from)
        except ValueError:
            raise _err(422, "VALIDATION_ERROR") from None

        # Insert office (UNIQUE constraint on code guards concurrent creates)
        try:
            with db.begin_nested():
                db.execute(
                    text("""
                        INSERT INTO offices(office_id, code, name, address, region_code, zone_id,
                          organization_id, type_id, status, version, created_at, updated_at)
                        VALUES (:oid, :code, :name, :address, :region, :zone,
                          :org, :type, 'active', 1, :now, :now)
                    """),
                    {
                        "oid": office_id,
                        "code": body.code,
                        "name": body.code,  # name = code until updated
                        "address": body.address,
                        "region": region_code,
                        "zone": body.zone_id,
                        "org": body.organization_id,
                        "type": body.type_id,
                        "now": now,
                    },
                )
        except IntegrityError:
            raise _err(409, "DUPLICATE") from None

        # Register access_scopes entry for this office
        db.execute(
            text("""
                INSERT INTO access_scopes(kind, id, label)
                VALUES ('branch', :oid, :label)
                ON CONFLICT(kind, id) DO NOTHING
            """),
            {"oid": office_id, "label": body.code},
        )

        # Insert first passport atomically
        db.execute(
            text("""
                INSERT INTO passport_versions(id, office_id, valid_from, area_m2, floors,
                  ceiling_h, wall_material, windows_type, heating_type,
                  has_weather_control, attribute_origins, status, version, created_at)
                VALUES (:pid, :oid, :vf, :area, :floors, :ceiling, :wall, :win, :heat,
                  :hwc, CAST(:origins AS jsonb), 'approved', 1, :now)
            """),
            {
                "pid": passport_id,
                "oid": office_id,
                "vf": eff_from,
                "area": body.initial_passport.area_m2,
                "floors": body.initial_passport.floors,
                "ceiling": body.initial_passport.ceiling_height_m,
                "wall": body.initial_passport.wall_material,
                "win": body.initial_passport.windows_type,
                "heat": body.initial_passport.heating_type,
                "hwc": body.initial_passport.has_weather_control,
                "origins": json.dumps(
                    dict.fromkeys(body.initial_passport.model_fields_set, "registry_create")
                ),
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
            entity_type="office",
            entity_id=office_id,
            reason=body.reason,
            after={"code": body.code, "address": body.address, "region_id": body.region_id},
        )

        row = (
            db.execute(
                text(f"{_BRANCH_SELECT} WHERE o.office_id = :oid"),
                {"oid": office_id},
            )
            .mappings()
            .first()
        )

        result = _branch_full(db, row, context)
        return CommandResponse(
            201,
            result,
            {"etag": entity_tag(1)},
            result,
        )

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key,
        request_fingerprint=fp,
        authorize=lambda session: None,
        command=_cmd,
        replay_public_integer_fields=_PUBLIC_REPLAY_INTEGER_FIELDS,
    )
    db.commit()
    response.status_code = outcome.status
    for k, v in outcome.headers.items():
        response.headers[k] = v
    return outcome.replay_body


@router.get("/branches/{id}")
def get_branch(
    id: str,
    request: Request,
    response: Response,
    as_of: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    try:
        effective_date = date.fromisoformat(as_of) if as_of is not None else None
        if effective_date is not None and effective_date.isoformat() != as_of:
            raise ValueError
    except ValueError:
        raise _err(400, "BAD_REQUEST") from None
    # Apply scope predicate — hidden IDs and unknown IDs both return 404
    predicate, params = office_scope_predicate(context, alias="o")
    row = (
        db.execute(
            text(f"{_BRANCH_SELECT} WHERE o.office_id = :oid AND {predicate}"),
            {**params, "oid": id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")

    result = _branch_full(db, row, context, as_of=effective_date)
    response.headers["etag"] = entity_tag(row["version"])
    return result


@router.patch("/branches/{id}")
def patch_branch(
    id: str,
    body: PatchBranchInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    role = context.get("role")
    if role not in ("M", "R"):
        raise _err(403, "FORBIDDEN")

    expected_version = require_if_match(if_match)

    # Scope + lock
    predicate, params = office_scope_predicate(context, alias="o")
    row = (
        db.execute(
            text(f"{_BRANCH_SELECT} WHERE o.office_id = :oid AND {predicate} FOR UPDATE OF o"),
            {**params, "oid": id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    if row["version"] != expected_version:
        raise _err(412, "VERSION_CONFLICT")
    if row["status"] != "active":
        raise _err(409, "BRANCH_INACTIVE")

    actor_id = context["actor_id"]
    request_id = get_request_id(request)
    before = {"version": row["version"]}
    after = {"version": expected_version + 1}

    updates: dict = {}
    if body.address is not None:
        if role != "R":
            raise _err(403, "FORBIDDEN")
        updates["address"] = body.address
    if "opening_hours" in body.model_fields_set:
        updates["opening_hours"] = json.dumps(body.opening_hours)
    if "contact" in body.model_fields_set:
        updates["contact"] = json.dumps(body.contact)
    if "photo_id" in body.model_fields_set:
        from app.files import bind_branch_photo, unlink_branch_photo

        if body.photo_id is None:
            unlink_branch_photo(db, branch_id=id)
        else:
            bind_branch_photo(db, context, branch_id=id, photo_id=body.photo_id)
        updates["photo_id"] = body.photo_id

    before.update({field: row[field] for field in updates})
    after.update({field: getattr(body, field) for field in updates})

    # Update responsibles (only active employees of this office)
    prior_owners = _fetch_responsibles(db, id)
    for duty, owner_id_field in [
        ("reading", body.reading_owner_id),
        ("cleaning", body.cleaning_owner_id),
        ("visit", body.visit_owner_id),
    ]:
        if owner_id_field is None:
            continue
        field = f"{duty}_owner_id"
        previous = prior_owners[f"{duty}_owner"]
        before[field] = previous["id"] if previous is not None else None
        after[field] = owner_id_field
        # Verify user is an active E-role at this office
        is_active = db.execute(
            text("""
                SELECT 1 FROM assignments a
                JOIN users u ON u.id = a.user_id
                WHERE a.user_id = :uid AND a.role = 'E' AND a.scope_kind = 'branch'
                  AND a.scope_id = :oid AND a.status = 'active' AND u.status = 'active'
                  AND a.valid_from <= :business_date
                  AND (a.valid_until IS NULL OR a.valid_until >= :business_date)
                LIMIT 1
            """),
            {
                "uid": owner_id_field,
                "oid": id,
                "business_date": session_business_date(context.get("demo", False)),
            },
        ).scalar_one_or_none()
        if is_active is None:
            raise _err(422, "VALIDATION_ERROR")
        db.execute(
            text("""
                INSERT INTO office_responsibles(office_id, duty, user_id)
                VALUES (:oid, :duty, :uid)
                ON CONFLICT(office_id, duty) DO UPDATE
                  SET user_id = EXCLUDED.user_id, assigned_at = EXCLUDED.assigned_at
            """),
            {"oid": id, "duty": duty, "uid": owner_id_field},
        )

    set_parts = [f"{k} = :{k}" for k in updates]
    set_parts.extend(["version = version + 1", "updated_at = :now"])
    set_clause = ", ".join(set_parts)
    db.execute(
        text(f"UPDATE offices SET {set_clause} WHERE office_id = :oid"),
        {**updates, "now": datetime.now(UTC), "oid": id},
    )

    append_audit(
        db,
        actor_id=actor_id,
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=request_id,
        entity_type="office",
        entity_id=id,
        reason=body.reason,
        before=before,
        after=after,
    )

    row2 = (
        db.execute(
            text(f"{_BRANCH_SELECT} WHERE o.office_id = :oid"),
            {"oid": id},
        )
        .mappings()
        .first()
    )
    result = _branch_full(db, row2, context)
    db.commit()
    response.headers["etag"] = entity_tag(row2["version"])
    return result


@router.post("/branches/{id}/close")
def close_branch(
    id: str,
    body: CloseInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "R":
        raise _err(403, "FORBIDDEN")

    expected_version = require_if_match(if_match)
    key = parse_idempotency_key(idempotency_key)
    fp = fingerprint(
        "POST",
        f"/api/v1/branches/{id}/close",
        body.model_dump(),
        parameters={"if_match": expected_version},
    )
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _cmd() -> CommandResponse:
        predicate, params = office_scope_predicate(context, alias="o")
        row = (
            db.execute(
                text(f"{_BRANCH_SELECT} WHERE o.office_id = :oid AND {predicate} FOR UPDATE OF o"),
                {**params, "oid": id},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise _err(404, "NOT_FOUND")
        if row["version"] != expected_version:
            raise _err(412, "VERSION_CONFLICT")
        if row["status"] != "active":
            raise _err(409, "BRANCH_INACTIVE")

        db.execute(
            text(
                "UPDATE offices SET status = 'closed', version = version + 1, "
                "updated_at = :now WHERE office_id = :oid"
            ),
            {"now": datetime.now(UTC), "oid": id},
        )

        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="office",
            entity_id=id,
            reason=body.reason,
            before={"status": "active", "version": expected_version},
            after={"status": "closed"},
        )

        row2 = (
            db.execute(
                text(f"{_BRANCH_SELECT} WHERE o.office_id = :oid"),
                {"oid": id},
            )
            .mappings()
            .first()
        )
        result = _branch_full(db, row2, context)
        return CommandResponse(200, result, {"etag": entity_tag(row2["version"])}, result)

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key,
        request_fingerprint=fp,
        authorize=lambda session: scoped_office_lookup(session, context, id),
        command=_cmd,
        replay_public_integer_fields=_PUBLIC_REPLAY_INTEGER_FIELDS,
    )
    db.commit()
    response.status_code = outcome.status
    for k, v in outcome.headers.items():
        response.headers[k] = v
    return outcome.replay_body


@router.post("/branches/{id}/merge")
def merge_branch(
    id: str,
    body: MergeInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if context.get("role") != "R":
        raise _err(403, "FORBIDDEN")
    if body.target_branch_id == id:
        raise _err(422, "VALIDATION_ERROR")

    expected_version = require_if_match(if_match)
    key = parse_idempotency_key(idempotency_key)
    fp = fingerprint(
        "POST",
        f"/api/v1/branches/{id}/merge",
        body.model_dump(),
        parameters={"if_match": expected_version},
    )
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _cmd() -> CommandResponse:
        predicate, params = office_scope_predicate(context, alias="o")

        # Lock both offices in ascending office_id order to avoid deadlocks
        oid1, oid2 = sorted([id, body.target_branch_id])
        pair_pred = f"o.office_id IN (:oid1, :oid2) AND {predicate}"
        rows = (
            db.execute(
                text(f"{_BRANCH_SELECT} WHERE {pair_pred} ORDER BY o.office_id FOR UPDATE OF o"),
                {**params, "oid1": oid1, "oid2": oid2},
            )
            .mappings()
            .all()
        )
        rows_by_id = {r["office_id"]: r for r in rows}

        source = rows_by_id.get(id)
        target = rows_by_id.get(body.target_branch_id)

        if source is None:
            raise _err(404, "NOT_FOUND")
        if source["version"] != expected_version:
            raise _err(412, "VERSION_CONFLICT")
        if source["status"] != "active":
            raise _err(409, "BRANCH_INACTIVE")
        if target is None:
            raise _err(422, "VALIDATION_ERROR")  # target not in scope
        if target["status"] != "active":
            raise _err(422, "VALIDATION_ERROR")

        db.execute(
            text(
                "UPDATE offices SET status = 'merged', merged_into_id = :target_id, "
                "version = version + 1, updated_at = :now WHERE office_id = :oid"
            ),
            {"target_id": body.target_branch_id, "now": datetime.now(UTC), "oid": id},
        )

        append_audit(
            db,
            actor_id=actor_id,
            principal_id=context["principal_user_id"],
            delegation_id=context.get("delegation_id"),
            context_id=context["id"],
            request_id=request_id,
            entity_type="office",
            entity_id=id,
            reason=body.reason,
            before={"status": "active", "version": expected_version},
            after={"status": "merged", "merged_into_id": body.target_branch_id},
        )

        row2 = (
            db.execute(
                text(f"{_BRANCH_SELECT} WHERE o.office_id = :oid"),
                {"oid": id},
            )
            .mappings()
            .first()
        )
        result = _branch_full(db, row2, context)
        return CommandResponse(200, result, {"etag": entity_tag(row2["version"])}, result)

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key,
        request_fingerprint=fp,
        authorize=lambda session: scoped_office_lookup(session, context, id),
        command=_cmd,
        replay_public_integer_fields=_PUBLIC_REPLAY_INTEGER_FIELDS,
    )
    db.commit()
    response.status_code = outcome.status
    for k, v in outcome.headers.items():
        response.headers[k] = v
    return outcome.replay_body
