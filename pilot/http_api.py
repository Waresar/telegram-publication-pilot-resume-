"""Small JSON HTTP API based on ThreadingHTTPServer."""

from __future__ import annotations

import hmac
import json
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Settings
from .db import initialize
from .errors import ConflictError, NotFoundError, PilotError, ValidationError
from .service import PilotService


POST_PATH = re.compile(r"^/v1/posts/([^/]+)$")
APPROVE_PATH = re.compile(r"^/v1/posts/([^/]+)/approve$")
JOB_PATH = re.compile(r"^/v1/jobs/([^/]+)$")


class PilotHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_server(settings: Settings) -> PilotHTTPServer:
    """Initialize storage and construct (but do not start) the HTTP server."""
    settings.require_pilot_secret()
    initialize(settings.database_path)
    service = PilotService(settings.database_path)

    class Handler(BaseHTTPRequestHandler):
        server_version = "TelegramPilot/0.1"
        sys_version = ""

        def log_message(self, format_string: str, *args: Any) -> None:
            # Keep stdlib access logging, without request headers or secrets.
            super().log_message(format_string, *args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: int, code: str, message: str) -> None:
            self._send_json(status, {"error": {"code": code, "message": message}})

        def _read_json(self) -> dict[str, Any]:
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise ValidationError("Content-Type must be application/json")
            length_raw = self.headers.get("Content-Length")
            if length_raw is None:
                raise ValidationError("Content-Length is required")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValidationError("invalid Content-Length") from exc
            if length <= 0:
                raise ValidationError("JSON body is required")
            if length > settings.max_body_bytes:
                raise ValidationError("request body is too large")
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError("request body must be valid UTF-8 JSON") from exc
            if not isinstance(payload, dict):
                raise ValidationError("JSON body must be an object")
            return payload

        def _require_secret(self) -> None:
            supplied = self.headers.get("X-Pilot-Secret", "")
            if not hmac.compare_digest(supplied.encode("utf-8"), settings.pilot_secret.encode("utf-8")):
                raise PermissionError("invalid pilot secret")

        def _discard_request_body(self) -> None:
            """Drain a bounded rejected body so Windows can return the JSON 401 cleanly."""
            length_raw = self.headers.get("Content-Length")
            try:
                remaining = int(length_raw) if length_raw is not None else 0
            except ValueError:
                return
            if remaining <= 0 or remaining > settings.max_body_bytes:
                return
            while remaining:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    return
                remaining -= len(chunk)

        def _handle_expected_error(self, exc: Exception) -> None:
            if isinstance(exc, ValidationError):
                self._error(HTTPStatus.BAD_REQUEST, "validation_error", str(exc))
            elif isinstance(exc, NotFoundError):
                self._error(HTTPStatus.NOT_FOUND, "not_found", str(exc))
            elif isinstance(exc, ConflictError):
                self._error(HTTPStatus.CONFLICT, "conflict", str(exc))
            elif isinstance(exc, PermissionError):
                self._error(HTTPStatus.UNAUTHORIZED, "unauthorized", str(exc))
            else:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", "internal server error")

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            try:
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(HTTPStatus.OK, {"status": "ok"})
                    return
                if parsed.path.startswith("/v1/"):
                    self._require_secret()
                match = POST_PATH.fullmatch(parsed.path)
                if match:
                    self._send_json(HTTPStatus.OK, {"post": service.get_post(match.group(1))})
                    return
                match = JOB_PATH.fullmatch(parsed.path)
                if match:
                    self._send_json(HTTPStatus.OK, {"job": service.get_job(match.group(1))})
                    return
                if parsed.path == "/v1/jobs":
                    query = parse_qs(parsed.query)
                    try:
                        limit = int(query.get("limit", ["100"])[0])
                    except ValueError as exc:
                        raise ValidationError("limit must be an integer") from exc
                    self._send_json(HTTPStatus.OK, {"jobs": service.list_jobs(limit=limit)})
                    return
                self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
            except PermissionError as exc:
                self._discard_request_body()
                self._handle_expected_error(exc)
            except PilotError as exc:
                self._handle_expected_error(exc)
            except Exception:
                self._handle_expected_error(RuntimeError())

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            try:
                parsed = urlparse(self.path)
                if parsed.path.startswith("/v1/"):
                    self._require_secret()
                if parsed.path == "/v1/posts":
                    payload = self._read_json()
                    post, replayed = service.create_post(
                        chat_id=payload.get("chat_id"),
                        text=payload.get("text"),
                        idempotency_key=self.headers.get("Idempotency-Key"),
                    )
                    self._send_json(
                        HTTPStatus.OK if replayed else HTTPStatus.CREATED,
                        {"post": post, "idempotent_replay": replayed},
                    )
                    return

                match = APPROVE_PATH.fullmatch(parsed.path)
                if match:
                    payload = self._read_json()
                    approval, job, replayed = service.approve_post(
                        post_id=match.group(1),
                        actor=payload.get("actor"),
                        idempotency_key=self.headers.get("Idempotency-Key"),
                        source="api",
                    )
                    self._send_json(
                        HTTPStatus.OK if replayed else HTTPStatus.CREATED,
                        {"approval": approval, "job": job, "idempotent_replay": replayed},
                    )
                    return

                if parsed.path == "/v1/webhooks/approvals":
                    payload = self._read_json()
                    event_id = payload.get("event_id")
                    if not isinstance(event_id, str) or not event_id.strip():
                        raise ValidationError("event_id must be a non-empty string")
                    if len(event_id) > 180:
                        raise ValidationError("event_id must be at most 180 characters")
                    approval, job, replayed = service.approve_post(
                        post_id=payload.get("post_id"),
                        actor=payload.get("actor"),
                        idempotency_key=f"webhook:{event_id.strip()}",
                        source="webhook",
                    )
                    self._send_json(
                        HTTPStatus.OK if replayed else HTTPStatus.CREATED,
                        {"approval": approval, "job": job, "idempotent_replay": replayed},
                    )
                    return

                self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
            except PermissionError as exc:
                self._discard_request_body()
                self._handle_expected_error(exc)
            except PilotError as exc:
                self._handle_expected_error(exc)
            except Exception:
                self._handle_expected_error(RuntimeError())

    return PilotHTTPServer((settings.host, settings.port), Handler)


def serve(settings: Settings) -> None:
    server = build_server(settings)
    try:
        print(f"HTTP API listening on http://{settings.host}:{server.server_port}", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
