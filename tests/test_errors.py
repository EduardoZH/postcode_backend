"""
tests/test_errors.py — Error shape, media type, status and header tests.

Covers acceptance criteria §3 and §4 of B01 / B01-R1:
- 404 NOT_FOUND
- 422 VALIDATION_ERROR (missing / wrong body fields)
- 400 BAD_REQUEST (invalid JSON syntax — strict, not 422)
- 405 METHOD_NOT_ALLOWED with Allow header preserved
- 500 INTERNAL_ERROR (no raw exception text in public response or operational logs)
- 503 SERVICE_UNAVAILABLE (readiness, via shared error path)
- request_id uniqueness across repeated calls
- request_id matches X-Request-ID header on every response
- Operational log association: error_code present for 400, 422, 500, 503; absent for 200
- No synthetic sensitive values in operational record (captured log inspection)
- Client-supplied X-Request-ID is ignored; server always generates its own
"""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient


def _assert_error_envelope(body: dict, code: str | None = None) -> dict:
    """Assert ErrorEnvelope shape and return the inner error dict."""
    assert "error" in body, f"Expected 'error' key, got: {body}"
    err = body["error"]
    assert "code" in err
    assert "message" in err
    assert isinstance(err["fields"], dict)
    assert isinstance(err["details"], dict)
    assert "request_id" in err
    if code:
        assert err["code"] == code, f"Expected code={code}, got {err['code']}"
    return err


class TestNotFound:
    def test_404_status(self, client: TestClient) -> None:
        resp = client.get("/api/v1/does-not-exist")
        assert resp.status_code == 404

    def test_404_content_type(self, client: TestClient) -> None:
        resp = client.get("/api/v1/does-not-exist")
        assert "application/json" in resp.headers["content-type"]

    def test_404_error_envelope(self, client: TestClient) -> None:
        resp = client.get("/api/v1/does-not-exist")
        _assert_error_envelope(resp.json(), "NOT_FOUND")

    def test_404_request_id_header(self, client: TestClient) -> None:
        resp = client.get("/api/v1/does-not-exist")
        assert "X-Request-ID" in resp.headers

    def test_404_request_id_matches_body(self, client: TestClient) -> None:
        resp = client.get("/api/v1/does-not-exist")
        err = resp.json()["error"]
        assert err["request_id"] == resp.headers["X-Request-ID"]


class TestValidationError:
    def test_422_missing_field(self, client_with_error_routes: TestClient) -> None:
        # POST /test/validate requires 'name' field
        resp = client_with_error_routes.post(
            "/test/validate", json={}, headers={"Content-Type": "application/json"}
        )
        assert resp.status_code == 422

    def test_422_content_type(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/validate", json={})
        assert "application/json" in resp.headers["content-type"]

    def test_422_error_envelope(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/validate", json={})
        _assert_error_envelope(resp.json(), "VALIDATION_ERROR")

    def test_422_fields_populated(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/validate", json={})
        err = resp.json()["error"]
        assert err["fields"]  # at least one field error

    def test_422_request_id_matches(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/validate", json={})
        err = resp.json()["error"]
        assert err["request_id"] == resp.headers["X-Request-ID"]

    def test_422_no_raw_body_fragment_in_response(
        self, client_with_error_routes: TestClient
    ) -> None:
        """Original request body fragments must not appear in the 422 response."""
        resp = client_with_error_routes.post(
            "/test/validate",
            json={"name": 12345, "extra": "secret-body-fragment-422"},
        )
        assert resp.status_code == 422
        assert "secret-body-fragment-422" not in resp.text
        assert "12345" not in resp.text

    def test_422_operational_log_has_error_code(
        self, client_with_error_routes: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Operational log entry must include request_id, status=422, duration, error_code."""
        with caplog.at_level(logging.INFO, logger="app.middleware"):
            resp = client_with_error_routes.post("/test/validate", json={})
        req_id = resp.headers["X-Request-ID"]
        mw_logs = [r.message for r in caplog.records if r.name == "app.middleware"]
        assert any(
            req_id in m
            and "method=POST" in m
            and "path=/test/validate" in m
            and "status=422" in m
            and "duration_ms=" in m
            and "error_code=VALIDATION_ERROR" in m
            for m in mw_logs
        ), f"Expected operational log for 422 with request_id={req_id}, got: {mw_logs!r}"


class TestBadJson:
    def test_400_bad_json_strict(self, client_with_error_routes: TestClient) -> None:
        """Invalid JSON syntax must return exactly 400 BAD_REQUEST, never 422."""
        resp = client_with_error_routes.post(
            "/test/validate",
            content=b"{not valid json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
        assert "application/json" in resp.headers["content-type"]
        body = resp.json()
        err = _assert_error_envelope(body, "BAD_REQUEST")
        assert err["request_id"] == resp.headers["X-Request-ID"]

    def test_400_no_raw_error_in_body(self, client_with_error_routes: TestClient) -> None:
        """Raw JSON parser internals and body fragments must not appear in response body."""
        resp = client_with_error_routes.post(
            "/test/validate",
            content=b'{"secret_fragment": not valid json',
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
        body_text = resp.text
        assert "Expecting property name" not in body_text
        assert "JSONDecodeError" not in body_text
        assert "secret_fragment" not in body_text
        assert "not valid json" not in body_text

    def test_400_operational_log_has_error_code(
        self, client_with_error_routes: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Operational log entry must include request_id, status=400, duration, error_code."""
        with caplog.at_level(logging.INFO, logger="app.middleware"):
            resp = client_with_error_routes.post(
                "/test/validate",
                content=b"{not valid json",
                headers={"Content-Type": "application/json"},
            )
        req_id = resp.headers["X-Request-ID"]
        mw_logs = [r.message for r in caplog.records if r.name == "app.middleware"]
        assert any(
            req_id in m
            and "method=POST" in m
            and "path=/test/validate" in m
            and "status=400" in m
            and "duration_ms=" in m
            and "error_code=BAD_REQUEST" in m
            for m in mw_logs
        ), f"Expected operational log for 400 with request_id={req_id}, got: {mw_logs!r}"


class TestMethodNotAllowed:
    def test_405_status(self, client_with_error_routes: TestClient) -> None:
        # POST on a GET-only route
        resp = client_with_error_routes.post("/test/method-only", json={})
        assert resp.status_code == 405

    def test_405_content_type(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/method-only", json={})
        assert "application/json" in resp.headers["content-type"]

    def test_405_error_envelope(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/method-only", json={})
        _assert_error_envelope(resp.json(), "METHOD_NOT_ALLOWED")

    def test_405_allow_header_preserved(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/method-only", json={})
        # Allow header must be present (e.g. "GET")
        assert "allow" in resp.headers or "Allow" in resp.headers

    def test_405_request_id_matches(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.post("/test/method-only", json={})
        err = resp.json()["error"]
        assert err["request_id"] == resp.headers["X-Request-ID"]


class TestInternalError:
    def test_500_status(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.get("/test/crash")
        assert resp.status_code == 500

    def test_500_content_type(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.get("/test/crash")
        assert "application/json" in resp.headers["content-type"]

    def test_500_error_envelope(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.get("/test/crash")
        _assert_error_envelope(resp.json(), "INTERNAL_ERROR")

    def test_500_no_raw_exception_in_body(self, client_with_error_routes: TestClient) -> None:
        """Raw exception text must NOT appear in the public response body."""
        resp = client_with_error_routes.get("/test/crash")
        body_text = resp.text
        assert "synthetic internal error" not in body_text
        assert "RuntimeError" not in body_text
        assert "Traceback" not in body_text

    def test_500_no_raw_exception_in_logs(
        self, client_with_error_routes: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Raw exception text, traceback, cookies and body must NOT appear in logs."""
        with caplog.at_level(logging.DEBUG):
            client_with_error_routes.get(
                "/test/crash",
                headers={"Cookie": "session=super-secret-cookie-val"},
            )
        log_text = " ".join(caplog.messages)
        assert "synthetic internal error" not in log_text, (
            f"Exception message leaked into logs: {log_text!r}"
        )
        assert "Traceback" not in log_text, f"Traceback leaked into logs: {log_text!r}"
        assert "super-secret-cookie-val" not in log_text, (
            f"Cookie value leaked into logs: {log_text!r}"
        )

    def test_500_operational_log_has_error_code(
        self, client_with_error_routes: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Operational log entry must include request_id, status=500, duration, error_code."""
        with caplog.at_level(logging.INFO, logger="app.middleware"):
            resp = client_with_error_routes.get("/test/crash")
        req_id = resp.headers["X-Request-ID"]
        mw_logs = [r.message for r in caplog.records if r.name == "app.middleware"]
        assert any(
            req_id in m
            and "method=GET" in m
            and "path=/test/crash" in m
            and "status=500" in m
            and "duration_ms=" in m
            and "error_code=INTERNAL_ERROR" in m
            for m in mw_logs
        ), f"Expected operational log for 500 with request_id={req_id}, got: {mw_logs!r}"

    def test_500_request_id_matches(self, client_with_error_routes: TestClient) -> None:
        resp = client_with_error_routes.get("/test/crash")
        err = resp.json()["error"]
        assert err["request_id"] == resp.headers["X-Request-ID"]


class TestServiceUnavailable:
    def test_503_operational_log_has_error_code(
        self, not_ready_client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Operational log entry must include request_id, status=503, duration, error_code."""
        with caplog.at_level(logging.INFO, logger="app.middleware"):
            resp = not_ready_client.get("/health/ready")
        req_id = resp.headers["X-Request-ID"]
        mw_logs = [r.message for r in caplog.records if r.name == "app.middleware"]
        assert any(
            req_id in m
            and "method=GET" in m
            and "path=/health/ready" in m
            and "status=503" in m
            and "duration_ms=" in m
            and "error_code=SERVICE_UNAVAILABLE" in m
            for m in mw_logs
        ), f"Expected operational log for 503 with request_id={req_id}, got: {mw_logs!r}"

    def test_503_uses_shared_error_path(self, not_ready_client: TestClient) -> None:
        """503 readiness response must have X-Error-Code header (set by shared _response())."""
        resp = not_ready_client.get("/health/ready")
        assert resp.status_code == 503
        assert resp.headers.get("X-Error-Code") == "SERVICE_UNAVAILABLE"


class TestRequestIdUniqueness:
    def test_request_ids_are_unique(self, client: TestClient) -> None:
        """Repeated requests must receive different request IDs."""
        ids = [client.get("/health/live").headers["X-Request-ID"] for _ in range(5)]
        assert len(set(ids)) == 5, f"Expected 5 unique IDs, got: {ids}"

    def test_request_id_on_success_response(self, client: TestClient) -> None:
        """X-Request-ID is present on successful responses too."""
        resp = client.get("/health/live")
        assert "X-Request-ID" in resp.headers
        assert resp.headers["X-Request-ID"]

    def test_operational_log_linkage(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Operational log entry for 200 links request_id, operation, status, duration_ms."""
        with caplog.at_level(logging.INFO, logger="app.middleware"):
            resp = client.get("/health/live")
        req_id = resp.headers["X-Request-ID"]
        mw_logs = [r.message for r in caplog.records if r.name == "app.middleware"]
        assert any(
            req_id in m
            and "method=GET" in m
            and "path=/health/live" in m
            and "status=200" in m
            and "duration_ms=" in m
            and "error_code=" not in m
            for m in mw_logs
        ), f"Expected operational log for 200 with request_id={req_id}, got: {mw_logs!r}"

    def test_200_operational_log_no_error_code(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Operational log for a 200 response must NOT include an error_code field."""
        with caplog.at_level(logging.INFO, logger="app.middleware"):
            client.get("/health/live")
        # The log line should not contain 'error_code='
        for msg in caplog.messages:
            if "/health/live" in msg:
                assert "error_code=" not in msg, f"Unexpected error_code in 200 log: {msg!r}"
                break

    def test_client_x_request_id_header_ignored(self, client: TestClient) -> None:
        """A client-supplied X-Request-ID must be replaced by the server-generated one."""
        fake_id = "client-fake-id-00000000"
        resp = client.get("/health/live", headers={"X-Request-ID": fake_id})
        server_id = resp.headers["X-Request-ID"]
        assert server_id != fake_id, (
            f"Server must not echo the client-supplied X-Request-ID; got {server_id!r}"
        )
        assert len(server_id) == 36  # UUID4 format
