"""B08 — the caller's own account profile."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db
from app.branches import _err
from app.commands import append_audit, entity_tag, require_if_match
from app.middleware import get_request_id

router = APIRouter(prefix="/api/v1")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PROFILE_FIELDS = ("full_name", "position", "work_email", "notifications_enabled")


class ProfilePatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    full_name: str | None = None
    position: str | None = None
    work_email: str | None = None
    notifications_enabled: bool | None = None

    @field_validator("full_name")
    @classmethod
    def nonempty_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Must not be blank")
        return value

    @field_validator("position")
    @classmethod
    def position_text(cls, value: str | None) -> str | None:
        return value

    @field_validator("work_email")
    @classmethod
    def valid_email(cls, value: str | None) -> str | None:
        if value is None:
            return value
        normalized = value.strip()
        if len(normalized) > 320 or not _EMAIL_RE.fullmatch(normalized):
            raise ValueError("Must be a valid email")
        return normalized


def _profile(db: Session, actor_id: str) -> dict:
    row = (
        db.execute(
            text("""
                SELECT id, version, full_name, position, work_email, notifications_enabled
                FROM users WHERE id = :id
            """),
            {"id": actor_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(401, "UNAUTHENTICATED")
    return dict(row)


@router.get("/me")
def get_me(
    response: Response,
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    profile = _profile(db, context["actor_id"])
    response.headers["etag"] = entity_tag(profile["version"])
    return profile


@router.patch("/me")
def patch_me(
    body: ProfilePatchInput,
    request: Request,
    response: Response,
    if_match: str | None = Header(None),
    x_csrf_token: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    expected_version = require_if_match(if_match)
    changes = {
        field: value
        for field, value in body.model_dump(exclude_unset=True).items()
        if field in _PROFILE_FIELDS
    }
    if any(value is None for value in changes.values()):
        raise _err(422, "VALIDATION_ERROR")
    if not changes:
        raise _err(422, "VALIDATION_ERROR")

    row = (
        db.execute(
            text("""
                SELECT id, version, full_name, position, work_email, notifications_enabled
                FROM users WHERE id = :id
            """),
            {"id": context["actor_id"]},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(401, "UNAUTHENTICATED")
    if row["version"] != expected_version:
        raise _err(412, "VERSION_CONFLICT")

    before = {field: row[field] for field in changes}
    set_parts = [f"{field} = :{field}" for field in changes]
    params: dict = dict(changes)
    if "work_email" in changes:
        set_parts.extend(["normalized_email = :normalized_email"])
        params["normalized_email"] = changes["work_email"].strip().lower()
    set_parts.extend(["version = version + 1", "updated_at = :now"])
    params.update(
        {
            "now": datetime.now(UTC),
            "id": context["actor_id"],
            "expected_version": expected_version,
        }
    )
    try:
        changed = db.execute(
            text(
                f"UPDATE users SET {', '.join(set_parts)} "
                "WHERE id = :id AND version = :expected_version"
            ),
            params,
        ).rowcount
    except IntegrityError as exc:
        db.rollback()
        if "normalized_email" in str(exc.orig):
            raise _err(409, "DUPLICATE") from None
        raise
    if changed != 1:
        raise _err(412, "VERSION_CONFLICT")

    append_audit(
        db,
        actor_id=context["actor_id"],
        principal_id=context["principal_user_id"],
        delegation_id=context.get("delegation_id"),
        context_id=context["id"],
        request_id=get_request_id(request),
        entity_type="user",
        entity_id=context["actor_id"],
        reason="profile update",
        before={**before, "version": expected_version},
        after={**changes, "version": expected_version + 1},
    )
    db.commit()
    profile = _profile(db, context["actor_id"])
    response.headers["etag"] = entity_tag(profile["version"])
    return profile
