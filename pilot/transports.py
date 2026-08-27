"""Delivery transports: deterministic dry-run and Telegram Bot API."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol

from .errors import ConfigurationError


class TransportError(Exception):
    """A delivery attempt failed in a way that may be retried."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class Transport(Protocol):
    name: str

    def send(self, *, chat_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
        """Deliver one post or raise TransportError."""


class DryRunTransport:
    """A no-network transport used for development and smoke tests."""

    name = "dry-run"

    def send(self, *, chat_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
        return {
            "ok": True,
            "dry_run": True,
            "chat_id": chat_id,
            "text_length": len(text),
            "delivery_key": idempotency_key,
        }


def _redact(value: str, token: str) -> str:
    value = value.replace(token, "<redacted>") if token else value
    value = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<redacted>", value)
    return value[:1000]


def _retry_after(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    parameters = payload.get("parameters")
    if not isinstance(parameters, dict):
        return None
    value = parameters.get("retry_after")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return float(value)
    return None


class TelegramTransport:
    """Telegram Bot API sendMessage client implemented with urllib."""

    name = "telegram"

    def __init__(
        self,
        token: str,
        *,
        timeout_seconds: float = 15.0,
        base_url: str = "https://api.telegram.org",
        opener: Callable[..., Any] | None = None,
    ) -> None:
        if not token or not token.strip():
            raise ConfigurationError("TELEGRAM_BOT_TOKEN is required for telegram transport")
        self._token = token.strip()
        self._timeout_seconds = timeout_seconds
        self._base_url = base_url.rstrip("/")
        self._opener = opener or urllib.request.urlopen

    def send(self, *, chat_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
        # Telegram does not expose an idempotency parameter for sendMessage. The job id
        # is retained in our attempt log, but an ambiguous network timeout can duplicate.
        del idempotency_key
        url = f"{self._base_url}/bot{self._token}/sendMessage"
        body = json.dumps(
            {"chat_id": chat_id, "text": text}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=self._timeout_seconds) as response:
                raw = response.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            try:
                error_raw = exc.read(4096).decode("utf-8", errors="replace")
                error_payload = json.loads(error_raw)
            except Exception:
                error_payload = None
            detail = (
                error_payload.get("description", str(exc.reason))
                if isinstance(error_payload, dict)
                else str(exc.reason)
            )
            raise TransportError(
                f"Telegram HTTP {exc.code}: {_redact(str(detail), self._token)}",
                retry_after_seconds=_retry_after(error_payload),
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(
                f"Telegram network error: {_redact(str(exc), self._token)}"
            ) from exc

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TransportError("Telegram returned invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            description = payload.get("description", "unknown Telegram error") if isinstance(payload, dict) else "invalid response"
            raise TransportError(
                f"Telegram rejected sendMessage: {_redact(str(description), self._token)}",
                retry_after_seconds=_retry_after(payload),
            )
        return payload


def build_transport(name: str, *, telegram_token: str = "", timeout_seconds: float = 15.0) -> Transport:
    normalized = name.strip().lower()
    if normalized == "dry-run":
        return DryRunTransport()
    if normalized == "telegram":
        return TelegramTransport(telegram_token, timeout_seconds=timeout_seconds)
    raise ConfigurationError("transport must be 'dry-run' or 'telegram'")
