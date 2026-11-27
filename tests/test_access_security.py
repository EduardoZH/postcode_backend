"""Unit checks for B04 proxy trust and session-bound CSRF values."""

from __future__ import annotations

from starlette.requests import Request

from app.access import _cookie_secure, csrf_for


def _request(peer: str, scheme: str, forwarded_proto: str = "") -> Request:
    headers = [(b"x-forwarded-proto", forwarded_proto.encode())] if forwarded_proto else []
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": scheme,
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": headers,
            "client": (peer, 1234),
            "server": ("example.test", 443 if scheme == "https" else 80),
        }
    )


def test_secure_cookie_only_trusts_configured_proxy(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "10.8.0.0/16")
    assert _cookie_secure(_request("10.8.4.2", "http", "https"))
    assert not _cookie_secure(_request("198.51.100.4", "http", "https"))
    assert _cookie_secure(_request("198.51.100.4", "https"))


def test_csrf_value_is_stable_and_session_bound(monkeypatch):
    monkeypatch.setenv("CSRF_HMAC_KEY", "synthetic-test-csrf-hmac-key-0123456789")
    first = csrf_for("session-hash-one")
    assert csrf_for("session-hash-one") == first
    assert csrf_for("session-hash-two") != first


def test_noncanonical_cookie_rejected_before_database(monkeypatch):
    import secrets

    import pytest
    from fastapi import HTTPException

    from app.access import get_db
    from app.state import AppState

    # Nonzero unused base64 bits have the right alphabet/length but are not canonical.
    raw = secrets.token_urlsafe(32)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    bad = raw[:-1] + alphabet[alphabet.index(raw[-1]) + 1]
    for prefix in ("l1_", "d1_"):
        request = _request("127.0.0.1", "http")
        request.scope["headers"] = [(b"cookie", f"session={prefix}{bad}".encode())]
        with pytest.raises(HTTPException) as exc:
            next(get_db(request, AppState()))
        assert exc.value.status_code == 401
