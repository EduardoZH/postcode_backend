"""Unit tests for B08 private file validation and temporary-file hygiene."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from PIL import Image

from app.files import (
    _database_directory,
    _detect_image,
    _safe_filename,
    _stored_path,
    _validate_declared_type,
    cleanup_temp_files,
    storage_root,
)


def _image(fmt: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (6, 6), (10, 20, 30)).save(buffer, fmt)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("fmt", "media_type"),
    (("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")),
)
def test_detect_image_uses_real_content(fmt: str, media_type: str) -> None:
    assert _detect_image(_image(fmt))[0] == media_type


def test_detect_image_rejects_corrupt_and_empty_bytes() -> None:
    for payload in (b"", b"not an image", _image("PNG")[:-8]):
        with pytest.raises(HTTPException):
            _detect_image(payload)


def test_declared_type_must_match_real_bytes() -> None:
    _validate_declared_type("photo.png", "image/png", "image/png")
    _validate_declared_type("photo.png", "application/octet-stream", "image/png")
    with pytest.raises(HTTPException):
        _validate_declared_type("photo.jpg", "image/jpeg", "image/png")
    with pytest.raises(HTTPException):
        _validate_declared_type("photo.png", "image/png", "image/jpeg")


def test_filename_strips_paths_and_control_characters() -> None:
    assert _safe_filename("../../etc/passwd") == "passwd"
    assert _safe_filename("C:\\photos\\shot.png") == "shot.png"
    assert _safe_filename("bad\x00name.png") == "badname.png"
    assert _safe_filename(None) == "photo"


def test_cleanup_removes_only_stale_temporaries(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("FILE_STORAGE_DIR", str(tmp_path / "files"))
    root = storage_root()
    directory = root / "primary"
    directory.mkdir(parents=True)
    stale = directory / ".tmp-stale"
    fresh = directory / ".tmp-fresh"
    keep = directory / "published-file"
    stale.write_bytes(b"stale")
    fresh.write_bytes(b"fresh")
    keep.write_bytes(b"keep")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    cleanup_temp_files(max_age_seconds=3600)
    assert not stale.exists()
    assert fresh.exists()
    assert keep.exists()
    assert Path(directory).is_dir()


def _png_header(width: int, height: int) -> bytes:
    """A valid PNG header without pixel data, used to test pre-decode limits."""
    import struct
    import zlib

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def test_oversized_header_is_rejected_before_pixel_decoding(monkeypatch) -> None:
    decoded: list[int] = []

    def fail_load(self, *args, **kwargs):
        decoded.append(1)
        raise AssertionError("pixel decoding must not run for oversized headers")

    monkeypatch.setattr(Image.Image, "load", fail_load)
    for width, height in ((7000, 7000), (30000, 10), (100_000, 100_000)):
        with pytest.raises(HTTPException) as error:
            _detect_image(_png_header(width, height))
        assert error.value.status_code == 415
    assert decoded == []


class _FakeSession:
    def __init__(self, database: str) -> None:
        self.database = database

    def scalar(self, _statement):
        return self.database


def test_database_directories_do_not_collide_after_sanitizing() -> None:
    spaced = _database_directory(_FakeSession("app db"))
    underscored = _database_directory(_FakeSession("app_db"))
    assert spaced != underscored
    assert _database_directory(_FakeSession("app_db")) == underscored
    assert len(spaced) <= 63 and "/" not in spaced
    assert spaced.startswith("app_db-")


def test_existing_storage_keys_stay_readable(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("FILE_STORAGE_DIR", str(tmp_path / "files"))
    legacy = tmp_path / "files" / "legacy_db" / "0123456789abcdef"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"old")
    resolved = _stored_path("legacy_db/0123456789abcdef")
    assert resolved == legacy.resolve()
