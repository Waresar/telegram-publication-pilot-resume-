"""Durable one-job worker with a 1/5/30 minute retry schedule."""

from __future__ import annotations

import json
import re
import time
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from .db import connect
from .transports import Transport


Clock = Callable[[], float]
DEFAULT_RETRY_DELAYS = (60.0, 300.0, 1800.0)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="milliseconds")


def _safe_error(exc: Exception) -> str:
    text = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<redacted>", str(exc))
    return text[:1000] or exc.__class__.__name__


def _response_json(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(encoded) <= 20000:
        return encoded
    return json.dumps({"truncated": True, "preview": encoded[:19000]}, ensure_ascii=False)


class JobWorker:
    """Claims and executes due jobs one at a time."""

    def __init__(
        self,
        database_path: str,
        transport: Transport,
        *,
        retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
        clock: Clock = time.time,
        lease_seconds: float = 300.0,
    ) -> None:
        if any(delay < 0 for delay in retry_delays):
            raise ValueError("retry delays must be non-negative")
        self.database_path = database_path
        self.transport = transport
        self.retry_delays = tuple(float(delay) for delay in retry_delays)
        self.clock = clock
        self.lease_seconds = float(lease_seconds)

    @staticmethod
    def _audit(
        connection: Any,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        payload: dict[str, Any],
        now: float,
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events
                (aggregate_type, aggregate_id, event_type, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                aggregate_type,
                aggregate_id,
                event_type,
                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                _iso(now),
            ),
        )

    def _recover_expired_leases(self, connection: Any, now: float) -> None:
        stale_jobs = connection.execute(
            "SELECT id, post_id FROM jobs WHERE status = 'running' AND locked_at <= ?",
            (now - self.lease_seconds,),
        ).fetchall()
        for job in stale_jobs:
            attempt = connection.execute(
                """
                SELECT id, attempt_no FROM delivery_attempts
                WHERE job_id = ? AND status = 'started'
                ORDER BY attempt_no DESC LIMIT 1
                """,
                (job["id"],),
            ).fetchone()
            if attempt is None:
                # Defensive recovery for a legacy/incomplete claim.
                attempt_no = connection.execute(
                    "SELECT attempt_count + 1 FROM jobs WHERE id = ?", (job["id"],)
                ).fetchone()[0]
            else:
                attempt_no = attempt["attempt_no"]
                connection.execute(
                    """
                    UPDATE delivery_attempts
                    SET status = 'failed', error = 'worker lease expired', finished_at = ?
                    WHERE id = ? AND status = 'started'
                    """,
                    (_iso(now), attempt["id"]),
                )
            if attempt_no <= len(self.retry_delays):
                status = "retry"
                available_at = now + self.retry_delays[attempt_no - 1]
            else:
                status = "dead"
                available_at = now
                connection.execute(
                    "UPDATE posts SET status = 'failed', updated_at = ? WHERE id = ?",
                    (_iso(now), job["post_id"]),
                )
            connection.execute(
                """
                UPDATE jobs
                SET status = ?, attempt_count = ?, available_at = ?, locked_at = NULL,
                    last_error = 'worker lease expired', updated_at = ?
                WHERE id = ?
                """,
                (status, attempt_no, available_at, _iso(now), job["id"]),
            )
            self._audit(
                connection,
                "job",
                job["id"],
                "job.lease_expired",
                {"attempt_no": attempt_no, "next_status": status},
                now,
            )

    def _claim(self) -> dict[str, Any] | None:
        now = self.clock()
        with closing(connect(self.database_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._recover_expired_leases(connection, now)
            job = connection.execute(
                """
                SELECT j.*, p.chat_id, p.text
                FROM jobs AS j
                JOIN posts AS p ON p.id = j.post_id
                WHERE j.status IN ('queued', 'retry') AND j.available_at <= ?
                ORDER BY j.available_at, j.created_at, j.id
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if job is None:
                return None
            attempt_no = job["attempt_count"] + 1
            connection.execute(
                "UPDATE jobs SET status = 'running', locked_at = ?, updated_at = ? WHERE id = ?",
                (now, _iso(now), job["id"]),
            )
            cursor = connection.execute(
                """
                INSERT INTO delivery_attempts
                    (job_id, attempt_no, transport, status, started_at)
                VALUES (?, ?, ?, 'started', ?)
                """,
                (job["id"], attempt_no, self.transport.name, _iso(now)),
            )
            self._audit(
                connection,
                "job",
                job["id"],
                "delivery.started",
                {"attempt_no": attempt_no, "transport": self.transport.name},
                now,
            )
            claimed = dict(job)
            claimed["attempt_no"] = attempt_no
            claimed["attempt_id"] = cursor.lastrowid
            return claimed

    def _succeed(self, job: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
        now = self.clock()
        with closing(connect(self.database_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE delivery_attempts
                SET status = 'succeeded', response_json = ?, finished_at = ?
                WHERE id = ? AND status = 'started'
                """,
                (_response_json(response), _iso(now), job["attempt_id"]),
            )
            connection.execute(
                """
                UPDATE jobs
                SET status = 'succeeded', attempt_count = ?, locked_at = NULL,
                    last_error = NULL, updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (job["attempt_no"], _iso(now), job["id"]),
            )
            connection.execute(
                "UPDATE posts SET status = 'delivered', updated_at = ? WHERE id = ?",
                (_iso(now), job["post_id"]),
            )
            self._audit(
                connection,
                "job",
                job["id"],
                "delivery.succeeded",
                {"attempt_no": job["attempt_no"], "transport": self.transport.name},
                now,
            )
        return {
            "processed": True,
            "outcome": "succeeded",
            "job_id": job["id"],
            "attempt_no": job["attempt_no"],
        }

    def _fail(self, job: dict[str, Any], exc: Exception) -> dict[str, Any]:
        now = self.clock()
        error = _safe_error(exc)
        attempt_no = job["attempt_no"]
        transport_retry_after = getattr(exc, "retry_after_seconds", None)
        if not isinstance(transport_retry_after, (int, float)) or transport_retry_after < 0:
            transport_retry_after = 0.0
        if attempt_no <= len(self.retry_delays):
            next_status = "retry"
            retry_delay = max(self.retry_delays[attempt_no - 1], float(transport_retry_after))
            available_at = now + retry_delay
        else:
            next_status = "dead"
            available_at = now

        with closing(connect(self.database_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE delivery_attempts
                SET status = 'failed', error = ?, finished_at = ?
                WHERE id = ? AND status = 'started'
                """,
                (error, _iso(now), job["attempt_id"]),
            )
            connection.execute(
                """
                UPDATE jobs
                SET status = ?, attempt_count = ?, available_at = ?, locked_at = NULL,
                    last_error = ?, updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (next_status, attempt_no, available_at, error, _iso(now), job["id"]),
            )
            if next_status == "dead":
                connection.execute(
                    "UPDATE posts SET status = 'failed', updated_at = ? WHERE id = ?",
                    (_iso(now), job["post_id"]),
                )
            self._audit(
                connection,
                "job",
                job["id"],
                "delivery.failed",
                {
                    "attempt_no": attempt_no,
                    "error": error,
                    "next_status": next_status,
                    "retry_at": available_at if next_status == "retry" else None,
                    "transport_retry_after_seconds": (
                        transport_retry_after if transport_retry_after else None
                    ),
                },
                now,
            )
        return {
            "processed": True,
            "outcome": next_status,
            "job_id": job["id"],
            "attempt_no": attempt_no,
            "available_at": available_at if next_status == "retry" else None,
            "transport_retry_after_seconds": (
                transport_retry_after if transport_retry_after else None
            ),
            "error": error,
        }

    def run_once(self) -> dict[str, Any]:
        """Process at most one due job and return a machine-readable summary."""
        job = self._claim()
        if job is None:
            return {"processed": False, "outcome": "idle"}
        try:
            response = self.transport.send(
                chat_id=job["chat_id"], text=job["text"], idempotency_key=job["id"]
            )
        except Exception as exc:  # Every transport failure must settle the durable attempt.
            return self._fail(job, exc)
        return self._succeed(job, response)
