"""
tests/test_health.py — Health and readiness endpoint tests.

Covers:
- GET /health/live  → 200 {"status": "ok"} (always)
- GET /health/ready → 200 {"status": "ready"} after startup
- GET /health/ready → 503 ErrorEnvelope before startup (readiness not met)
- GET /health/live  → 200 even when readiness is 503 (liveness independent)
- Both responses include X-Request-ID header
"""

from __future__ import annotations

from fastapi.testclient import TestClient


class TestLiveness:
    def test_liveness_200(self, client: TestClient) -> None:
        resp = client.get("/health/live")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_liveness_has_request_id(self, client: TestClient) -> None:
        resp = client.get("/health/live")
        assert "X-Request-ID" in resp.headers
        assert resp.headers["X-Request-ID"]

    def test_liveness_200_while_not_ready(self, not_ready_client: TestClient) -> None:
        """Liveness must stay 200 even when readiness is 503."""
        resp = not_ready_client.get("/health/live")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


class TestReadiness:
    def test_readiness_503_after_startup_without_database(self) -> None:
        from app.main import create_app

        with TestClient(create_app(), raise_server_exceptions=False) as no_database_client:
            resp = no_database_client.get("/health/ready")
            assert resp.status_code == 503
            assert resp.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

    def test_readiness_200_after_startup(self, client: TestClient) -> None:
        resp = client.get("/health/ready")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ready"}

    def test_readiness_503_before_startup(self, not_ready_client: TestClient) -> None:
        resp = not_ready_client.get("/health/ready")
        assert resp.status_code == 503

    def test_readiness_503_error_envelope(self, not_ready_client: TestClient) -> None:
        resp = not_ready_client.get("/health/ready")
        body = resp.json()
        assert "error" in body
        err = body["error"]
        assert err["code"] == "SERVICE_UNAVAILABLE"
        assert "message" in err
        assert isinstance(err["fields"], dict)
        assert isinstance(err["details"], dict)
        assert "request_id" in err

    def test_readiness_503_has_request_id_header(self, not_ready_client: TestClient) -> None:
        resp = not_ready_client.get("/health/ready")
        assert "X-Request-ID" in resp.headers

    def test_readiness_503_request_id_matches_body(self, not_ready_client: TestClient) -> None:
        resp = not_ready_client.get("/health/ready")
        assert resp.json()["error"]["request_id"] == resp.headers.get("X-Request-ID")

    def test_readiness_has_request_id_header_when_ready(self, client: TestClient) -> None:
        resp = client.get("/health/ready")
        assert "X-Request-ID" in resp.headers

    def test_single_app_lifecycle_before_and_after_startup(self, monkeypatch) -> None:
        """One app instance transitions from 503 pre-startup to 200 after real lifespan."""
        from sqlalchemy import create_engine

        from app.main import create_app

        monkeypatch.setattr("app.health.check_database", lambda _engine: True)

        application = create_app()
        application.state.app_state.engine = create_engine("sqlite://")
        client = TestClient(application, raise_server_exceptions=False)

        # Before lifespan startup: liveness is 200, readiness is 503
        live_before = client.get("/health/live")
        assert live_before.status_code == 200
        assert live_before.json() == {"status": "ok"}

        ready_before = client.get("/health/ready")
        assert ready_before.status_code == 503
        assert ready_before.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

        # Enter real lifespan: startup marks app ready
        with client:
            live_after = client.get("/health/live")
            assert live_after.status_code == 200
            assert live_after.json() == {"status": "ok"}

            ready_after = client.get("/health/ready")
            assert ready_after.status_code == 200
            assert ready_after.json() == {"status": "ready"}
