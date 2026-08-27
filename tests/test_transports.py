from __future__ import annotations

import io
import json
import unittest
import urllib.error

from pilot.transports import TelegramTransport, TransportError


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, limit: int) -> bytes:
        return self.payload[:limit]


class RecordingOpener:
    def __init__(self, response: FakeResponse | None = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls = []

    def __call__(self, request, *, timeout: float):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return self.response


class TelegramTransportTest(unittest.TestCase):
    def test_contract_posts_utf8_json_and_accepts_success_envelope(self) -> None:
        token = "fake-token"
        opener = RecordingOpener(FakeResponse({"ok": True, "result": {"message_id": 7}}))
        transport = TelegramTransport(
            token,
            base_url="https://telegram.invalid/",
            opener=opener,
        )
        result = transport.send(chat_id="@channel", text="Привет", idempotency_key="job-1")
        self.assertTrue(result["ok"])
        self.assertNotIn(token, json.dumps(result))
        request, timeout = opener.calls[0]
        self.assertEqual("https://telegram.invalid/botfake-token/sendMessage", request.full_url)
        self.assertEqual("POST", request.method)
        self.assertEqual("application/json", request.headers["Content-type"])
        self.assertEqual(15.0, timeout)
        self.assertEqual(
            {"chat_id": "@channel", "text": "Привет"},
            json.loads(request.data.decode("utf-8")),
        )

    def test_http_429_extracts_retry_after_and_does_not_expose_token(self) -> None:
        token = "123:super-secret"
        error = urllib.error.HTTPError(
            f"https://api.telegram.org/bot{token}/sendMessage",
            429,
            "Too Many Requests",
            {},
            io.BytesIO(
                json.dumps(
                    {
                        "ok": False,
                        "error_code": 429,
                        "description": f"rate limited near {token}",
                        "parameters": {"retry_after": 123},
                    }
                ).encode()
            ),
        )
        opener = RecordingOpener(error=error)
        with self.assertRaises(TransportError) as caught:
            TelegramTransport(token, opener=opener).send(
                chat_id="1", text="x", idempotency_key="job"
            )
        self.assertNotIn(token, str(caught.exception))
        self.assertEqual(123.0, caught.exception.retry_after_seconds)

    def test_ok_false_envelope_extracts_retry_after(self) -> None:
        opener = RecordingOpener(
            FakeResponse(
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 91},
                }
            )
        )
        with self.assertRaises(TransportError) as caught:
            TelegramTransport("fake-token", opener=opener).send(
                chat_id="1", text="x", idempotency_key="job"
            )
        self.assertEqual(91.0, caught.exception.retry_after_seconds)


if __name__ == "__main__":
    unittest.main()
