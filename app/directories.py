"""B07 — configurable §09 directories and their scoped catalogue entries."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StrictInt, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db, office_scope_predicate, valid_region_id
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
from app.metering import effective_tariff_bands
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

DIRECTORY_KEYS = ("resource", "type", "equipment", "job", "incident", "contractor")
REGIONAL_KEYS = frozenset({"contractor"})

# DATABASE.md dictionary families that already have a public §09 counterpart. The
# remaining keys have no uploaded CSV family yet; B10 resolves them on import.
CSV_FAMILY_TO_KEY = {
    "resources": "resource",
    "work_types": "job",
    "building_types": "type",
}

PATCH_ENTRY = "PATCH /directories/{key}/entries/{id}"
ARCHIVE_ENTRY = "POST /directories/{key}/entries/{id}/archive"
_ENTRY_ACTION_ORDER = (PATCH_ENTRY, ARCHIVE_ENTRY)

_FAMILY_FIELDS = {
    "resource": frozenset({"unit", "tariff_bands"}),
    "type": frozenset(),
    "equipment": frozenset(),
    "job": frozenset({"frequency_days"}),
    "incident": frozenset(),
    "contractor": frozenset({"region_id", "contact", "contract_ref"}),
}
_REQUIRED_FIELDS = {
    "resource": ("unit",),
    "job": ("frequency_days",),
    "contractor": ("region_id", "contact", "contract_ref"),
}
_ENTRY_COLUMNS = """
    i.id, i.code, i.name, i.unit, i.tariff_bands, i.frequency_days, i.region_id,
    i.contact, i.contract_ref, i.archived, i.version
"""


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def parse_bool_param(value: str | None) -> bool | None:
    """Parse the literal contract booleans; anything else is a bad request."""
    if value is None:
        return None
    if value == "true":
        return True
    if value == "false":
        return False
    raise _err(400, "BAD_REQUEST")


def validate_entry_changes(key: str, values: dict[str, Any]) -> None:
    """Reject family fields that do not apply to the requested dictionary."""
    allowed = _FAMILY_FIELDS[key]
    for field in values:
        if field in {"name", "reason"}:
            continue
        if field not in allowed:
            raise _err(422, "VALIDATION_ERROR")


def validate_entry_fields(key: str, values: dict[str, Any]) -> None:
    """Creation requires every mandatory family field and no unrelated fields."""
    validate_entry_changes(key, values)
    for field in _REQUIRED_FIELDS.get(key, ()):
        value = values.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise _err(422, "VALIDATION_ERROR")


def entry_actions(key: str, context: dict, archived: bool) -> list[str]:
    """Canonical action keys computed from the same rights as the mutation routes."""
    if archived or not can_write_entries(key, context):
        return []
    return list(_ENTRY_ACTION_ORDER)


def can_write_entries(key: str, context: dict) -> bool:
    """A owns global catalogues; R owns regional contractors inside the chosen scope."""
    if key in REGIONAL_KEYS:
        return context.get("role") == "R" and context.get("scope_kind") in {"region", "network"}
    return context.get("role") == "A"


def _require_dictionary(db: Session, key: str) -> dict:
    row = (
        db.execute(
            text("SELECT key, label, regional FROM dictionaries WHERE key = :key AND NOT archived"),
            {"key": key},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    return dict(row)


def _region_exists(db: Session, region_code: int) -> bool:
    return (
        db.scalar(
            text("SELECT 1 FROM regions WHERE region_code = :region_code"),
            {"region_code": region_code},
        )
        is not None
    )


def entry_scope_predicate(context: dict, alias: str = "i") -> tuple[str, dict]:
    """SQL fragment limiting contractor entries to regions visible in this context."""
    role = context.get("role")
    if role == "A":
        # Technical view of the whole regional catalogue (D10).
        return "TRUE", {}
    if role == "R":
        if context.get("scope_kind") == "region":
            if not valid_region_id(str(context.get("scope_id"))):
                raise _err(403, "SCOPE_FORBIDDEN")
            return f"{alias}.region_id = :entry_region", {"entry_region": int(context["scope_id"])}
        if context.get("scope_kind") == "network":
            # A network-granted R manages contractors of every region.
            return "TRUE", {}
        raise _err(403, "SCOPE_FORBIDDEN")
    predicate, params = office_scope_predicate(context, alias="o")
    return (
        f"{alias}.region_id IN (SELECT o.region_code FROM offices o WHERE {predicate})",
        params,
    )


def _visible_region(db: Session, context: dict, region_code: int) -> bool:
    role = context.get("role")
    if role == "A":
        return True
    if role == "R":
        if context.get("scope_kind") == "region":
            if not valid_region_id(str(context.get("scope_id"))):
                return False
            return int(context["scope_id"]) == region_code
        return context.get("scope_kind") == "network"
    predicate, params = office_scope_predicate(context, alias="o")
    return bool(
        db.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM offices o "
                f"WHERE {predicate} AND o.region_code = :region_code)"
            ),
            {**params, "region_code": region_code},
        )
    )


def _entry_payload(row: Any, key: str, context: dict) -> dict:
    archived = bool(row["archived"])
    payload: dict[str, Any] = {
        "id": row["id"],
        "version": row["version"],
        "allowed_actions": entry_actions(key, context, archived),
        "key": key,
        "name": row["name"],
        "archived": archived,
    }
    if key == "resource":
        payload["unit"] = row["unit"]
        payload["tariff_bands"] = list(row["tariff_bands"] or [])
    elif key == "job":
        payload["frequency_days"] = row["frequency_days"]
    elif key == "contractor":
        payload["region_id"] = str(row["region_id"])
        payload["contact"] = row["contact"]
        payload["contract_ref"] = row["contract_ref"]
    return payload


def _entry_visible(db: Session, context: dict, key: str, entry_id: str) -> None:
    predicate, params = entry_scope_predicate(context) if key in REGIONAL_KEYS else ("TRUE", {})
    row = db.execute(
        text(
            f"SELECT 1 FROM dictionary_items i WHERE i.id = :id "
            f"AND i.dictionary = :dict AND {predicate}"
        ),
        {**params, "id": entry_id, "dict": key},
    ).first()
    if row is None:
        raise _err(404, "NOT_FOUND")


def _authorize_entry_write(context: dict, key: str) -> None:
    if not can_write_entries(key, context):
        raise _err(403, "FORBIDDEN")


def _resource_is_referenced(db: Session, resource_id: str) -> bool:
    """Every meter and tariff row counts, including historical tariff versions."""
    return bool(
        db.scalar(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM meters m WHERE m.resource = :resource
                    UNION ALL
                    SELECT 1 FROM tariffs t WHERE t.resource = :resource
                )
            """),
            {"resource": resource_id},
        )
    )


def _resource_bands_are_referenced(db: Session, resource_id: str, bands: list[str]) -> bool:
    for band in bands:
        if db.scalar(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM meters m
                    WHERE m.resource = :resource AND m.tariff_band = :band
                    UNION ALL
                    SELECT 1 FROM tariffs t
                    WHERE t.resource = :resource AND t.tariff_band = :band
                )
            """),
            {"resource": resource_id, "band": band},
        ):
            return True
    return False


def catalogue_reference_in_use(
    db: Session, *, key: str, entry: Any, changes: dict[str, Any]
) -> bool:
    """Reject a unit change or a removed tariff band used by B09 references.

    A meter or tariff row referencing the resource protects its current unit and every
    band it uses. Bands follow the same rule as ``lock_resource_for_reference``: a
    missing or empty list means the implicit ``default`` base band. Therefore moving a
    used resource from the implicit ``default`` to an explicit list without ``default``
    removes that band. The original unit may be sent again, and unused bands may be
    removed.
    """
    if key != "resource":
        return False
    if (
        "unit" in changes
        and changes["unit"] != entry["unit"]
        and _resource_is_referenced(db, entry["id"])
    ):
        return True
    if "tariff_bands" in changes:
        removed = set(effective_tariff_bands(entry["tariff_bands"])) - set(
            effective_tariff_bands(changes["tariff_bands"])
        )
        if removed and _resource_bands_are_referenced(db, entry["id"], sorted(removed)):
            return True
    return False


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class EntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    unit: str | None = None
    tariff_bands: list[str] | None = None
    frequency_days: StrictInt | None = None
    region_id: str | None = None
    contact: str | None = None
    contract_ref: str | None = None
    reason: str

    @field_validator("name", "reason", "unit", "contact", "contract_ref")
    @classmethod
    def nonempty_text(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("frequency_days")
    @classmethod
    def positive_days(cls, value: int | None) -> int | None:
        if value is not None and not 1 <= value <= 2147483647:
            raise ValueError("Must be a positive PostgreSQL integer")
        return value

    @field_validator("tariff_bands")
    @classmethod
    def clean_bands(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if any(not band.strip() for band in value):
            raise ValueError("Bands must not be blank")
        return list(dict.fromkeys(value))


class EntryPatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    unit: str | None = None
    tariff_bands: list[str] | None = None
    frequency_days: StrictInt | None = None
    region_id: str | None = None
    contact: str | None = None
    contract_ref: str | None = None
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("name", "unit", "contact", "contract_ref", "region_id")
    @classmethod
    def nonempty_text(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("frequency_days")
    @classmethod
    def positive_days(cls, value: int | None) -> int | None:
        if value is not None and not 1 <= value <= 2147483647:
            raise ValueError("Must be a positive PostgreSQL integer")
        return value

    @field_validator("tariff_bands")
    @classmethod
    def clean_bands(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if any(not band.strip() for band in value):
            raise ValueError("Bands must not be blank")
        return list(dict.fromkeys(value))


class ArchiveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be blank")
        return value


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/directories")
def get_directories(
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    page_size = _parse_limit(limit)
    after = _decode_cursor(cursor)
    rows = (
        db.execute(
            text("""
                SELECT key, label, regional FROM dictionaries
                WHERE NOT archived AND (CAST(:after AS text) IS NULL OR key > :after)
                ORDER BY key LIMIT :n
            """),
            {"after": after, "n": page_size + 1},
        )
        .mappings()
        .all()
    )
    items = [
        {
            "key": row["key"],
            "label": row["label"],
            "regional": row["regional"],
            "editable": can_write_entries(row["key"], context),
        }
        for row in rows[:page_size]
    ]
    return {
        "items": items,
        "next_cursor": _encode_cursor(items[-1]["key"]) if len(rows) > page_size else None,
    }


@router.get("/directories/{key}/entries")
def get_entries(
    key: str,
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    q: str | None = Query(None),
    region_id: str | None = Query(None),
    include_archived: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    _require_dictionary(db, key)
    page_size = _parse_limit(limit)
    after = _decode_cursor(cursor)
    show_archived = parse_bool_param(include_archived) is True

    filters = ["i.dictionary = :dict"]
    params: dict[str, Any] = {"dict": key}
    if key in REGIONAL_KEYS:
        predicate, predicate_params = entry_scope_predicate(context)
        filters.append(predicate)
        params.update(predicate_params)
    if region_id is not None:
        if key not in REGIONAL_KEYS or not valid_region_id(region_id):
            raise _err(400, "BAD_REQUEST")
        region_code = int(region_id)
        if not _visible_region(db, context, region_code):
            raise _err(403, "SCOPE_FORBIDDEN")
        filters.append("i.region_id = :filter_region")
        params["filter_region"] = region_code
    if not show_archived:
        filters.append("NOT i.archived")
    if q is not None:
        filters.append("(i.name ILIKE :q OR i.code ILIKE :q)")
        params["q"] = f"%{q}%"
    if after is not None:
        filters.append("i.id > :after")
        params["after"] = after

    rows = (
        db.execute(
            text(
                f"SELECT {_ENTRY_COLUMNS} FROM dictionary_items i "
                f"WHERE {' AND '.join(filters)} ORDER BY i.id LIMIT :n"
            ),
            {**params, "n": page_size + 1},
        )
        .mappings()
        .all()
    )
    items = [_entry_payload(row, key, context) for row in rows[:page_size]]
    return {
        "items": items,
        "next_cursor": _encode_cursor(items[-1]["id"]) if len(rows) > page_size else None,
    }


@router.post("/directories/{key}/entries", status_code=201)
def post_entry(
    key: str,
    body: EntryInput,
    request: Request,
    response: Response,
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    _require_dictionary(db, key)
    if not can_write_entries(key, context):
        raise _err(403, "FORBIDDEN")
    values = body.model_dump(exclude_unset=True)
    validate_entry_fields(key, values)

    region_code: int | None = None
    if key in REGIONAL_KEYS:
        if not valid_region_id(body.region_id or ""):
            raise _err(422, "VALIDATION_ERROR")
        region_code = int(body.region_id)
        if not _region_exists(db, region_code):
            raise _err(422, "VALIDATION_ERROR")
        if not _visible_region(db, context, region_code):
            raise _err(403, "SCOPE_FORBIDDEN")

    key_uuid = parse_idempotency_key(idempotency_key)
    fp = fingerprint("POST", f"/api/v1/directories/{key}/entries", body.model_dump())
    actor_id = context["actor_id"]
    request_id = get_request_id(request)

    def _authorize() -> None:
        """Re-check the current rights, including regional scope, on every attempt."""
        _authorize_entry_write(context, key)
        if key in REGIONAL_KEYS and (
            region_code is None or not _visible_region(db, context, region_code)
        ):
            raise _err(403, "SCOPE_FORBIDDEN")

    def _authorize_replay(session: Session, row: Mapping[str, Any]) -> None:
        """A stored result is replayable only while its stable ID stays in scope.

        The request region is not enough: a network-granted R may have moved the
        created contractor to another region since the original call.
        """
        if key not in REGIONAL_KEYS:
            return
        stored_id = (row["response_body"] or {}).get("id")
        if not isinstance(stored_id, str) or not stored_id:
            raise _err(404, "NOT_FOUND")
        _entry_visible(session, context, key, stored_id)

    def _cmd() -> CommandResponse:
        if key in REGIONAL_KEYS:
            if not _region_exists(db, region_code):
                raise _err(422, "VALIDATION_ERROR")
            if not _visible_region(db, context, region_code):
                raise _err(403, "SCOPE_FORBIDDEN")
        item_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        db.execute(
            text("""
                INSERT INTO dictionary_items(
                  id, dictionary, code, name, unit, tariff_bands, frequency_days,
                  region_id, contact, contract_ref, created_at, updated_at)
                VALUES (:id, :dict, :code, :name, :unit, CAST(:bands AS jsonb),
                  :frequency, :region, :contact, :ref, :now, :now)
            """),
            {
                "id": item_id,
                "dict": key,
                "code": f"api-{item_id}",
                "name": body.name,
                "unit": body.unit,
                "bands": (
                    json.dumps(body.tariff_bands)
                    if body.tariff_bands is not None
                    else (json.dumps([]) if key == "resource" else None)
                ),
                "frequency": body.frequency_days,
                "region": region_code,
                "contact": body.contact,
                "ref": body.contract_ref,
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
            entity_type="dictionary_item",
            entity_id=item_id,
            reason=body.reason,
            after={"key": key, "name": body.name, "region_id": body.region_id},
        )
        row = (
            db.execute(
                text(f"SELECT {_ENTRY_COLUMNS} FROM dictionary_items i WHERE i.id = :id"),
                {"id": item_id},
            )
            .mappings()
            .one()
        )
        payload = _entry_payload(row, key, context)
        return CommandResponse(201, payload, {"etag": entity_tag(1)}, payload)

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key_uuid,
        request_fingerprint=fp,
        authorize=lambda session: _authorize(),
        command=_cmd,
        replay_authorize=_authorize_replay,
    )
    db.commit()
    response.status_code = outcome.status
    for header, value in outcome.headers.items():
        response.headers[header] = value
    return outcome.replay_body


@router.patch("/directories/{key}/entries/{id}")
def patch_entry(
    key: str,
    id: str,
    body: EntryPatchInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    _require_dictionary(db, key)
    if not can_write_entries(key, context):
        raise _err(403, "FORBIDDEN")
    expected_version = require_if_match(if_match)
    changes = {field: value for field, value in body.model_dump(exclude_unset=True).items()}
    changes.pop("reason", None)
    validate_entry_changes(key, changes)

    new_region: int | None = None
    if key in REGIONAL_KEYS and "region_id" in changes:
        if not valid_region_id(str(changes["region_id"])):
            raise _err(422, "VALIDATION_ERROR")
        new_region = int(changes["region_id"])

    predicate, params = entry_scope_predicate(context) if key in REGIONAL_KEYS else ("TRUE", {})
    row = (
        db.execute(
            text(
                f"SELECT {_ENTRY_COLUMNS} FROM dictionary_items i "
                f"WHERE i.id = :id AND i.dictionary = :dict AND {predicate} FOR UPDATE OF i"
            ),
            {**params, "id": id, "dict": key},
        )
        .mappings()
        .first()
    )
    # An entry of another dictionary, another region or a missing ID is the same 404.
    if row is None:
        raise _err(404, "NOT_FOUND")
    if row["version"] != expected_version:
        raise _err(412, "VERSION_CONFLICT")
    if row["archived"]:
        raise _err(409, "ENTRY_ARCHIVED")
    if key in REGIONAL_KEYS and new_region is not None:
        if not _region_exists(db, new_region):
            raise _err(422, "VALIDATION_ERROR")
        if not _visible_region(db, context, new_region):
            raise _err(403, "SCOPE_FORBIDDEN")
    if ("unit" in changes or "tariff_bands" in changes) and catalogue_reference_in_use(
        db, key=key, entry=row, changes=changes
    ):
        raise _err(409, "CATALOGUE_IN_USE")

    before = {field: row[field] for field in changes}
    after = dict(changes)

    set_parts: list[str] = []
    update_params: dict[str, Any] = {}
    for column in ("name", "unit", "contact", "contract_ref", "frequency_days"):
        if column in changes:
            set_parts.append(f"{column} = :{column}")
            update_params[column] = changes[column]
    if "tariff_bands" in changes:
        set_parts.append("tariff_bands = CAST(:tariff_bands AS jsonb)")
        update_params["tariff_bands"] = json.dumps(changes["tariff_bands"] or [])
    if new_region is not None:
        set_parts.append("region_id = :region_id")
        update_params["region_id"] = new_region
    set_parts.extend(["version = version + 1", "updated_at = :now"])
    db.execute(
        text(f"UPDATE dictionary_items SET {', '.join(set_parts)} WHERE id = :id"),
        {**update_params, "now": datetime.now(UTC), "id": id},
    )

    append_audit(
        db,
        actor_id=context["actor_id"],
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=get_request_id(request),
        entity_type="dictionary_item",
        entity_id=id,
        reason=body.reason,
        before={**before, "version": expected_version},
        after={**after, "version": expected_version + 1},
    )

    row2 = (
        db.execute(
            text(f"SELECT {_ENTRY_COLUMNS} FROM dictionary_items i WHERE i.id = :id"),
            {"id": id},
        )
        .mappings()
        .one()
    )
    payload = _entry_payload(row2, key, context)
    db.commit()
    response.headers["etag"] = entity_tag(row2["version"])
    return payload


@router.post("/directories/{key}/entries/{id}/archive")
def post_archive_entry(
    key: str,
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
    _require_dictionary(db, key)
    if not can_write_entries(key, context):
        raise _err(403, "FORBIDDEN")
    expected_version = require_if_match(if_match)
    key_uuid = parse_idempotency_key(idempotency_key)
    fp = fingerprint(
        "POST",
        f"/api/v1/directories/{key}/entries/{id}/archive",
        body.model_dump(),
        parameters={"if_match": expected_version},
    )
    actor_id = context["actor_id"]
    request_id = get_request_id(request)
    predicate_sql, predicate_params = (
        entry_scope_predicate(context) if key in REGIONAL_KEYS else ("TRUE", {})
    )

    def _cmd() -> CommandResponse:
        lock_sql = (
            f"SELECT {_ENTRY_COLUMNS} FROM dictionary_items i "
            f"WHERE i.id = :id AND i.dictionary = :dict AND {predicate_sql} FOR UPDATE OF i"
        )
        row = (
            db.execute(text(lock_sql), {**predicate_params, "id": id, "dict": key})
            .mappings()
            .first()
        )
        if row is None:
            raise _err(404, "NOT_FOUND")
        if row["version"] != expected_version:
            raise _err(412, "VERSION_CONFLICT")
        if row["archived"]:
            raise _err(409, "ENTRY_ARCHIVED")
        db.execute(
            text(
                "UPDATE dictionary_items SET archived = true, version = version + 1, "
                "updated_at = :now WHERE id = :id"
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
            entity_type="dictionary_item",
            entity_id=id,
            reason=body.reason,
            before={"archived": False, "version": expected_version},
            after={"archived": True, "version": expected_version + 1},
        )
        row2 = (
            db.execute(
                text(f"SELECT {_ENTRY_COLUMNS} FROM dictionary_items i WHERE i.id = :id"),
                {"id": id},
            )
            .mappings()
            .one()
        )
        payload = _entry_payload(row2, key, context)
        return CommandResponse(200, payload, {"etag": entity_tag(row2["version"])}, payload)

    outcome = execute_idempotently(
        db,
        actor_id=actor_id,
        context_id=context["id"],
        key=key_uuid,
        request_fingerprint=fp,
        authorize=lambda session: _entry_visible(session, context, key, id),
        command=_cmd,
    )
    db.commit()
    response.status_code = outcome.status
    for header, value in outcome.headers.items():
        response.headers[header] = value
    return outcome.replay_body
