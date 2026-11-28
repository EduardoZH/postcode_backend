"""B08 — private photo ingestion, content delivery and attachment links.

The bytes live on a private backend volume. PostgreSQL stores only metadata and the
server-generated ``storage_key``. Uploads are validated by real content (Pillow), not
by filename, and every file is isolated per database so an application and demo stand
that share a volume still cannot read each other's objects.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import tempfile
import time
import uuid
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image, UnidentifiedImageError
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import cookie_context, get_db, office_scope_predicate
from app.branches import _err
from app.commands import (
    CommandResponse,
    execute_idempotently,
    fingerprint,
    parse_idempotency_key,
)

router = APIRouter(prefix="/api/v1")

MAX_FILE_BYTES = 12 * 1024 * 1024
# Multipart headers and boundaries need a small allowance over the file limit.
MAX_REQUEST_BYTES = MAX_FILE_BYTES + 1024 * 1024
UNLINKED_TTL_HOURS = 24
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_SIDE = 20_000
_TEMP_PREFIX = ".tmp-"

PURPOSES = ("branch_photo", "reading_photo", "incident_photo", "visit_proof")
_PURPOSE_ROLES = {
    # Mirrors PATCH /branches/{id}: M/R work with branch cards.
    "branch_photo": frozenset({"M", "R"}),
    # Mirrors POST /readings: E enters readings for its own branch.
    "reading_photo": frozenset({"E"}),
    # Mirrors ticket creation: E/M/Z create incidents.
    "incident_photo": frozenset({"E", "M", "Z"}),
    # Mirrors POST /jobs/{id}/on-site: E records the on-site visit proof.
    "visit_proof": frozenset({"E"}),
}
_MEDIA_TYPES = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}
_EXTENSIONS = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}
_SAFE_DB_NAME = re.compile(r"[^A-Za-z0-9_.-]")
_FILENAME_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class _OverLimit(Exception):
    """Internal signal: the bounded receive rejected an oversized body."""


class UploadSizeLimitMiddleware:
    """Bound the request body before FastAPI buffers an oversized upload.

    The inner parser may convert our receive exception into a generic 400, so this
    middleware swallows that response and sends the canonical 413 envelope itself.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in {"/api/v1/files", "/api/v1/files/"}
        ):
            await self.app(scope, receive, send)
            return
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        try:
            declared = int(headers.get("content-length", ""))
        except ValueError:
            declared = None
        received = {"total": 0}
        exceeded = {"value": False}

        async def bounded_receive() -> dict:
            message = await receive()
            if message["type"] == "http.request":
                received["total"] += len(message.get("body", b""))
                if (declared is not None and declared > MAX_REQUEST_BYTES) or (
                    received["total"] > MAX_REQUEST_BYTES
                ):
                    exceeded["value"] = True
                    raise _OverLimit
            return message

        async def guarded_send(message: dict) -> None:
            if exceeded["value"]:
                return
            await send(message)

        try:
            await self.app(scope, bounded_receive, guarded_send)
        except _OverLimit:
            pass
        except BaseException:
            if not exceeded["value"]:
                raise
        if exceeded["value"]:
            await _send_error(
                send,
                scope,
                status=413,
                code="FILE_TOO_LARGE",
                message="The uploaded file exceeds the allowed size.",
            )


async def _send_error(send: Any, scope: dict, *, status: int, code: str, message: str) -> None:
    request_id = scope.get("state", {}).get("request_id", "")
    body = json.dumps(
        {
            "error": {
                "code": code,
                "message": message,
                "fields": {},
                "details": {},
                "request_id": request_id,
            }
        }
    ).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"x-error-code", code.encode()),
        (b"x-request-id", request_id.encode()),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def storage_root() -> Path:
    return Path(os.getenv("FILE_STORAGE_DIR", "var/files"))


def _database_directory(db: Session) -> str:
    """A stable, collision-free directory name for the current database.

    Sanitising alone maps distinct PostgreSQL names (for example ``a b`` and
    ``a_b``) to one directory, so a short hash of the raw name is appended. Existing
    rows keep their original ``storage_key`` and therefore remain readable.
    """
    name = str(db.scalar(text("SELECT current_database()")) or "primary")
    safe = _SAFE_DB_NAME.sub("_", name)[:40] or "primary"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
    return f"{safe}-{digest}"


def _safe_filename(value: str | None) -> str:
    name = (value or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _FILENAME_CONTROL.sub("", name).strip()
    return name[:200] or "photo"


def _detect_image(data: bytes) -> tuple[str, str]:
    """Return (media_type, format) from real bytes; reject substitutions and damage."""
    if not data:
        raise _err(415, "UNSUPPORTED_FILE")
    for format_name, media_type in _MEDIA_TYPES.items():
        if data.startswith(_magic(format_name)):
            detected = media_type
            break
    else:
        raise _err(415, "UNSUPPORTED_FILE")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            # Header parsing only: the dimension bounds are enforced before verify()
            # and load(), so an oversized image is never decoded.
            with Image.open(io.BytesIO(data)) as image:
                if image.format is None or _MEDIA_TYPES.get(image.format) != detected:
                    raise _err(415, "UNSUPPORTED_FILE")
                width, height = image.size
                if (
                    width > MAX_IMAGE_SIDE
                    or height > MAX_IMAGE_SIDE
                    or width * height > MAX_IMAGE_PIXELS
                ):
                    raise _err(415, "UNSUPPORTED_FILE")
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        SyntaxError,
        ValueError,
        Warning,
    ):
        raise _err(415, "UNSUPPORTED_FILE") from None
    return detected, format_name


def _magic(format_name: str) -> bytes:
    return {
        "JPEG": b"\xff\xd8\xff",
        "PNG": b"\x89PNG\r\n\x1a\n",
        "WEBP": b"RIFF",
    }[format_name]


def _validate_declared_type(filename: str | None, declared: str | None, detected: str) -> None:
    """Reject a declared image type or extension that contradicts the real bytes."""
    content_type = (declared or "").split(";", 1)[0].strip().lower()
    if content_type in _MEDIA_TYPES.values() and content_type != detected:
        raise _err(415, "UNSUPPORTED_FILE")
    extension = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    expected = _EXTENSIONS.get(extension)
    if expected is not None and expected != detected:
        raise _err(415, "UNSUPPORTED_FILE")


def _file_payload(row: Any) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "media_type": row["media_type"],
        "size": row["size"],
        "expires_at": row["expires_at"].isoformat()
        if isinstance(row["expires_at"], datetime)
        else str(row["expires_at"]),
    }


def _write_bytes(root: Path, database_dir: str, data: bytes) -> tuple[str, Path]:
    directory = root / database_dir
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / uuid.uuid4().hex
    descriptor, temporary = tempfile.mkstemp(prefix=_TEMP_PREFIX, dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        _unlink_quietly(Path(temporary))
        _unlink_quietly(target)
        raise
    return f"{database_dir}/{target.name}", target


def _unlink_quietly(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def cleanup_temp_files(max_age_seconds: int = 3600) -> None:
    """Remove abandoned upload temporaries; a crash never publishes a partial file."""
    root = storage_root()
    if not root.exists():
        return
    threshold = time.time() - max_age_seconds
    for path in root.rglob(f"{_TEMP_PREFIX}*"):
        try:
            if path.is_file() and path.stat().st_mtime < threshold:
                path.unlink()
        except OSError:
            continue


def _stored_path(storage_key: str) -> Path | None:
    root = storage_root().resolve()
    try:
        candidate = (root / storage_key).resolve()
    except (OSError, ValueError):
        return None
    if candidate != root and root not in candidate.parents:
        return None
    return candidate


def _check_upload_target(db: Session, context: dict, *, purpose: str, branch_id: str) -> dict:
    """Re-read the branch scope and the purpose-specific role on every attempt."""
    if purpose not in PURPOSES:
        raise _err(422, "VALIDATION_ERROR")
    predicate, params = office_scope_predicate(context, alias="o")
    row = (
        db.execute(
            text(f"""
                SELECT o.office_id, o.status FROM offices o
                WHERE o.office_id = :branch_id AND {predicate}
            """),
            {**params, "branch_id": branch_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise _err(404, "NOT_FOUND")
    if context.get("role") not in _PURPOSE_ROLES[purpose]:
        raise _err(403, "FORBIDDEN")
    if row["status"] != "active":
        raise _err(409, "BRANCH_INACTIVE")
    return dict(row)


@router.post("/files", status_code=201)
async def post_files(
    file: UploadFile = File(...),
    purpose: str = Form(...),
    branch_id: str = Form(...),
    x_csrf_token: str | None = Header(None),
    idempotency_key: str | None = Header(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    _check_upload_target(db, context, purpose=purpose, branch_id=branch_id)
    data = await file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise _err(413, "FILE_TOO_LARGE")
    media_type, _format = _detect_image(data)
    filename = _safe_filename(file.filename)
    _validate_declared_type(file.filename, file.content_type, media_type)

    key = parse_idempotency_key(idempotency_key)
    metadata = {
        "purpose": purpose,
        "branch_id": branch_id,
        "filename": filename,
        "media_type": media_type,
    }
    request_fingerprint = fingerprint("POST", "/api/v1/files", metadata, file_bytes=data)
    actor_id = context["actor_id"]
    written: dict[str, Path] = {}

    def _authorize(session: Session) -> None:
        _check_upload_target(session, context, purpose=purpose, branch_id=branch_id)

    def _cmd() -> CommandResponse:
        now = datetime.now(UTC)
        attachment_id = str(uuid.uuid4())
        storage_key, target = _write_bytes(storage_root(), _database_directory(db), data)
        written["path"] = target
        expires = now + timedelta(hours=UNLINKED_TTL_HOURS)
        row = {
            "id": attachment_id,
            "actor_id": actor_id,
            "context_id": context["id"],
            "purpose": purpose,
            "office_id": branch_id,
            "filename": filename,
            "media_type": media_type,
            "size": len(data),
            "storage_key": storage_key,
            "expires_at": expires,
            "created_at": now,
        }
        try:
            db.execute(
                text("""
                    INSERT INTO attachments(
                      id, actor_id, context_id, purpose, office_id, filename,
                      media_type, size, storage_key, expires_at, created_at)
                    VALUES (:id, :actor_id, :context_id, :purpose, :office_id, :filename,
                      :media_type, :size, :storage_key, :expires_at, :created_at)
                """),
                row,
            )
        except BaseException:
            _unlink_quietly(target)
            written.pop("path", None)
            raise
        payload = _file_payload(row)
        return CommandResponse(201, payload, {"content-type": "application/json"}, payload)

    try:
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
    except BaseException:
        if written.get("path") is not None:
            _unlink_quietly(written["path"])
        raise
    headers = {
        key: value for key, value in outcome.headers.items() if key.lower() != "content-type"
    }
    return JSONResponse(status_code=outcome.status, content=dict(outcome.body), headers=headers)


def _linked_parents(db: Session, attachment_id: str) -> list[Any]:
    return (
        db.execute(
            text("""
                SELECT parent_type, parent_id FROM attachment_links
                WHERE attachment_id = :attachment_id
            """),
            {"attachment_id": attachment_id},
        )
        .mappings()
        .all()
    )


def _may_read(db: Session, context: dict, attachment: Any, now: datetime) -> bool:
    links = _linked_parents(db, attachment["id"])
    if links:
        predicate, params = office_scope_predicate(context, alias="o")
        visible = db.scalar(
            text(f"""
                SELECT 1 FROM attachment_links l
                WHERE l.attachment_id = :attachment_id AND (
                  (l.parent_type = 'branch' AND EXISTS (
                     SELECT 1 FROM offices o
                     WHERE o.office_id = l.parent_id AND {predicate}
                  ))
                  OR (l.parent_type = 'reading' AND EXISTS (
                     SELECT 1 FROM readings r
                     JOIN meters m ON m.meter_id = r.meter_id
                     JOIN offices o ON o.office_id = m.office_id
                     WHERE r.reading_id = l.parent_id AND {predicate}
                  ))
                )
                LIMIT 1
            """),
            {**params, "attachment_id": attachment["id"]},
        )
        return visible is not None
    if attachment["actor_id"] != context["actor_id"]:
        return False
    if attachment["context_id"] != context["id"]:
        return False
    expires_at = attachment["expires_at"]
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)
    if expires_at <= now:
        return False
    predicate, params = office_scope_predicate(context, alias="o")
    return (
        db.scalar(
            text(f"""
                SELECT 1 FROM offices o
                WHERE o.office_id = :office_id AND {predicate}
            """),
            {**params, "office_id": attachment["office_id"]},
        )
        is not None
    )


@router.get("/files/{id}/content")
def get_file_content(
    id: str,
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    attachment = (
        db.execute(
            text("""
                SELECT id, actor_id, context_id, office_id, media_type, storage_key,
                       expires_at
                FROM attachments WHERE id = :id
            """),
            {"id": id},
        )
        .mappings()
        .first()
    )
    if attachment is None or not _may_read(db, context, attachment, datetime.now(UTC)):
        raise _err(404, "NOT_FOUND")
    path = _stored_path(attachment["storage_key"])
    if path is None or not path.is_file():
        raise _err(404, "NOT_FOUND")
    return FileResponse(
        path,
        media_type=attachment["media_type"],
        headers={"Cache-Control": "private, no-store"},
    )


# ---------------------------------------------------------------------------
# Shared attachment binding for B08/B11/B15/B16
# ---------------------------------------------------------------------------


def validate_attachment_for_link(
    db: Session,
    context: dict,
    *,
    attachment_id: str,
    purpose: str,
    office_id: str,
    parent_type: str,
    parent_id: str,
) -> dict:
    """Shared owner/purpose/office/expiry/link validation for any parent type.

    The caller owns the parent-row lock (B08 branch PATCH, B11 reading, B15 incident
    or visit). This function serializes competing bindings of the same attachment with
    a transaction advisory lock and never re-binds a file that already has a parent.
    """
    now = datetime.now(UTC)
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:attachment_id, 0))"),
        {"attachment_id": attachment_id},
    )
    attachment = (
        db.execute(
            text("""
                SELECT id, actor_id, context_id, purpose, office_id, expires_at
                FROM attachments WHERE id = :id
            """),
            {"id": attachment_id},
        )
        .mappings()
        .first()
    )
    if attachment is None:
        raise _err(404, "NOT_FOUND")
    if attachment["office_id"] != office_id:
        raise _err(404, "NOT_FOUND")
    if attachment["purpose"] != purpose:
        raise _err(422, "VALIDATION_ERROR")
    active_here = db.scalar(
        text("""
            SELECT 1 FROM attachment_links
            WHERE attachment_id = :attachment_id AND parent_type = :parent_type
              AND parent_id = :parent_id AND unlinked_at IS NULL
        """),
        {
            "attachment_id": attachment_id,
            "parent_type": parent_type,
            "parent_id": parent_id,
        },
    )
    if active_here is not None:
        return {**dict(attachment), "already_linked": True}
    if _linked_parents(db, attachment_id):
        # A file already attached to another parent is never re-bound silently.
        raise _err(404, "NOT_FOUND")
    if attachment["actor_id"] != context["actor_id"]:
        raise _err(404, "NOT_FOUND")
    if attachment["context_id"] != context["id"]:
        raise _err(404, "NOT_FOUND")
    if attachment["expires_at"] <= now:
        raise _err(404, "NOT_FOUND")
    return {**dict(attachment), "already_linked": False}


def link_attachment(
    db: Session,
    *,
    attachment_id: str,
    parent_type: str,
    parent_id: str,
    actor_id: str,
    now: datetime | None = None,
) -> None:
    """Close the parent's previous active link and register the new one."""
    timestamp = now or datetime.now(UTC)
    db.execute(
        text("""
            UPDATE attachment_links SET unlinked_at = :now
            WHERE parent_type = :parent_type AND parent_id = :parent_id
              AND unlinked_at IS NULL
        """),
        {"now": timestamp, "parent_type": parent_type, "parent_id": parent_id},
    )
    db.execute(
        text("""
            INSERT INTO attachment_links(
              id, attachment_id, parent_type, parent_id, actor_id, linked_at)
            VALUES (:id, :attachment_id, :parent_type, :parent_id, :actor_id, :now)
        """),
        {
            "id": str(uuid.uuid4()),
            "attachment_id": attachment_id,
            "parent_type": parent_type,
            "parent_id": parent_id,
            "actor_id": actor_id,
            "now": timestamp,
        },
    )


def bind_attachment(
    db: Session,
    context: dict,
    *,
    attachment_id: str,
    purpose: str,
    office_id: str,
    parent_type: str,
    parent_id: str,
) -> None:
    """Apply the shared rules and attach a validated file to a parent."""
    checked = validate_attachment_for_link(
        db,
        context,
        attachment_id=attachment_id,
        purpose=purpose,
        office_id=office_id,
        parent_type=parent_type,
        parent_id=parent_id,
    )
    if checked["already_linked"]:
        return
    link_attachment(
        db,
        attachment_id=attachment_id,
        parent_type=parent_type,
        parent_id=parent_id,
        actor_id=context["actor_id"],
    )


def unlink_attachment(db: Session, *, parent_type: str, parent_id: str) -> None:
    db.execute(
        text("""
            UPDATE attachment_links SET unlinked_at = :now
            WHERE parent_type = :parent_type AND parent_id = :parent_id
              AND unlinked_at IS NULL
        """),
        {"now": datetime.now(UTC), "parent_type": parent_type, "parent_id": parent_id},
    )


def bind_branch_photo(db: Session, context: dict, *, branch_id: str, photo_id: str) -> None:
    bind_attachment(
        db,
        context,
        attachment_id=photo_id,
        purpose="branch_photo",
        office_id=branch_id,
        parent_type="branch",
        parent_id=branch_id,
    )


def unlink_branch_photo(db: Session, *, branch_id: str) -> None:
    unlink_attachment(db, parent_type="branch", parent_id=branch_id)
