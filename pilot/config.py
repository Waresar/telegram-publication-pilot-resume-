"""Environment-backed runtime configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass

from .errors import ConfigurationError


def _port(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigurationError("PILOT_PORT must be an integer") from exc
    if not 0 <= parsed <= 65535:
        raise ConfigurationError("PILOT_PORT must be between 0 and 65535")
    return parsed


@dataclass(frozen=True)
class Settings:
    database_path: str
    host: str
    port: int
    pilot_secret: str
    transport: str
    telegram_token: str
    telegram_timeout_seconds: float = 15.0
    max_body_bytes: int = 1024 * 1024

    @classmethod
    def from_env(cls) -> "Settings":
        timeout_raw = os.environ.get("PILOT_TELEGRAM_TIMEOUT_SECONDS", "15")
        try:
            timeout = float(timeout_raw)
        except ValueError as exc:
            raise ConfigurationError("PILOT_TELEGRAM_TIMEOUT_SECONDS must be a number") from exc
        if timeout <= 0:
            raise ConfigurationError("PILOT_TELEGRAM_TIMEOUT_SECONDS must be positive")
        return cls(
            database_path=os.environ.get("PILOT_DATABASE", "pilot.db"),
            host=os.environ.get("PILOT_HOST", "127.0.0.1"),
            port=_port(os.environ.get("PILOT_PORT", "8080")),
            pilot_secret=os.environ.get("PILOT_SECRET", ""),
            transport=os.environ.get("PILOT_TRANSPORT", "dry-run"),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_timeout_seconds=timeout,
        )

    def require_pilot_secret(self) -> None:
        if not self.pilot_secret.strip():
            raise ConfigurationError("PILOT_SECRET is required to start the HTTP API")
