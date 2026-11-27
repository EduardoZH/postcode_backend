from __future__ import annotations

import uuid

import pytest
from fastapi import Header, HTTPException
from fastapi.testclient import TestClient

from app.commands import (
    entity_tag,
    fingerprint,
    parse_idempotency_key,
    require_if_match,
    require_if_none_match,
)
from app.main import create_app


@pytest.mark.parametrize(("value", "expected"), [('"7"', 7), ('"1"', 1)])
def test_if_match_accepts_only_strong_integer_etag(value: str, expected: int) -> None:
    assert require_if_match(value) == expected
    assert entity_tag(expected) == value


@pytest.mark.parametrize("value", [None, "7", 'W/"7"', '"0"', '"7", "8"', "*"])
def test_if_match_requires_one_strong_positive_integer(value: str | None) -> None:
    with pytest.raises(HTTPException) as error:
        require_if_match(value)
    assert error.value.status_code == (428 if value is None else 400)


@pytest.mark.parametrize("value", [None, '"7"', "* , *"])
def test_if_none_match_requires_star(value: str | None) -> None:
    with pytest.raises(HTTPException) as error:
        require_if_none_match(value)
    assert error.value.status_code == (428 if value is None else 400)


def test_idempotency_key_requires_canonical_uuid() -> None:
    key = uuid.uuid4()
    assert parse_idempotency_key(str(key)) == key
    for value in (None, "not-a-uuid", f"{{{key}}}"):
        with pytest.raises(HTTPException):
            parse_idempotency_key(value)


def test_fingerprint_covers_path_parameters_and_file_bytes() -> None:
    base = fingerprint("PUT", "/api/v1/fields/first", {"value": 3}, parameters={"mode": "x"})
    assert base != fingerprint(
        "PUT", "/api/v1/fields/second", {"value": 3}, parameters={"mode": "x"}
    )
    assert base != fingerprint(
        "PUT", "/api/v1/fields/first", {"value": 4}, parameters={"mode": "x"}
    )
    assert fingerprint("POST", "/upload", {}, file_bytes=b"a") != fingerprint(
        "POST", "/upload", {}, file_bytes=b"b"
    )


def test_invalid_conditional_headers_use_shared_error_envelope() -> None:
    application = create_app()

    def versioned(if_match: str | None = Header(default=None)):
        return {"version": require_if_match(if_match)}

    application.add_api_route("/test/versioned", versioned, methods=["PUT"])
    with TestClient(application) as client:
        missing = client.put("/test/versioned")
        malformed = client.put("/test/versioned", headers={"If-Match": '"7", "8"'})
    assert missing.status_code == 428
    assert missing.headers["X-Error-Code"] == "PRECONDITION_REQUIRED"
    assert missing.json()["error"]["code"] == "PRECONDITION_REQUIRED"
    assert malformed.status_code == 400
    assert malformed.headers["X-Error-Code"] == "BAD_REQUEST"
    assert malformed.json()["error"]["code"] == "BAD_REQUEST"
