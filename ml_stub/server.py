"""Deterministic internal-only ML placeholder HTTP service."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/health":
            self.send_error(404)
            return
        self._json(200, {"status": "ok", "stub": True})

    def do_POST(self) -> None:
        if self.path not in {"/analyze", "/predict-norm"}:
            self.send_error(404)
            return
        try:
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "invalid_json", "stub": True})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "json_object_required", "stub": True})
            return
        self._json(200, {"stub": True, "endpoint": self.path, "accepted": True})

    def _json(self, status: int, body: dict[str, object]) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, _format: str, *_args: object) -> None:
        return


ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
