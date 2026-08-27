from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pilot.config import Settings
from pilot.http_api import build_server


class HTTPAPITest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        settings = Settings(
            database_path=str(Path(self.temp.name) / "http.db"),
            host="127.0.0.1",
            port=0,
            pilot_secret="unit-test-secret",
            transport="dry-run",
            telegram_token="",
        )
        self.server = build_server(settings)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method: str, path: str, payload=None, headers=None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request_headers = dict(headers or {})
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health_create_secret_and_webhook_replay(self) -> None:
        status, health = self.request("GET", "/health")
        self.assertEqual((200, {"status": "ok"}), (status, health))

        status, error = self.request(
            "POST",
            "/v1/posts",
            {"chat_id": "@channel", "text": "HTTP post"},
            {"Idempotency-Key": "http-create-1"},
        )
        self.assertEqual(401, status)
        self.assertEqual("unauthorized", error["error"]["code"])

        api_headers = {
            "Idempotency-Key": "http-create-1",
            "X-Pilot-Secret": "unit-test-secret",
        }
        status, created = self.request(
            "POST",
            "/v1/posts",
            {"chat_id": "@channel", "text": "HTTP post"},
            api_headers,
        )
        self.assertEqual(201, status)
        post_id = created["post"]["id"]

        status, error = self.request("GET", f"/v1/posts/{post_id}")
        self.assertEqual(401, status)
        status, fetched = self.request(
            "GET", f"/v1/posts/{post_id}", headers={"X-Pilot-Secret": "unit-test-secret"}
        )
        self.assertEqual(200, status)
        self.assertEqual(post_id, fetched["post"]["id"])

        status, error = self.request(
            "POST",
            "/v1/webhooks/approvals",
            {"event_id": "evt-1", "post_id": post_id, "actor": "reviewer"},
            {"X-Pilot-Secret": "wrong"},
        )
        self.assertEqual(401, status)
        self.assertEqual("unauthorized", error["error"]["code"])

        headers = {"X-Pilot-Secret": "unit-test-secret"}
        status, approved = self.request(
            "POST",
            "/v1/webhooks/approvals",
            {"event_id": "evt-1", "post_id": post_id, "actor": "reviewer"},
            headers,
        )
        self.assertEqual(201, status)
        self.assertEqual("queued", approved["job"]["status"])

        status, replay = self.request(
            "POST",
            "/v1/webhooks/approvals",
            {"event_id": "evt-1", "post_id": post_id, "actor": "reviewer"},
            headers,
        )
        self.assertEqual(200, status)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(approved["job"]["id"], replay["job"]["id"])


if __name__ == "__main__":
    unittest.main()
