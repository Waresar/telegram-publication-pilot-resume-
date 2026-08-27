"""Transactional application service for posts, approvals, and jobs."""

from __future__ import annotations

import json
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable

from .db import connect
from .errors import ConflictError, NotFoundError, ValidationError


Clock = Callable[[], float]


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="milliseconds")


def _row(row: Any) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _require_string(value: Any, name: str, *, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")
    value = value.strip() if name != "text" else value
    if not value:
        raise ValidationError(f"{name} must not be empty")
    if len(value) > maximum:
        raise ValidationError(f"{name} must be at most {maximum} characters")
    return value


class PilotService:
    """Coordinates durable state transitions using short SQLite transactions."""

    def __init__(self, database_path: str, *, clock: Clock = time.time) -> None:
        self.database_path = database_path
        self.clock = clock

    def _audit(
        self,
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

    def create_post(
        self, *, chat_id: Any, text: Any, idempotency_key: Any
    ) -> tuple[dict[str, Any], bool]:
        chat_id = _require_string(chat_id, "chat_id", maximum=128)
        text = _require_string(text, "text", maximum=4096)
        key = _require_string(idempotency_key, "idempotency_key", maximum=200)
        now = self.clock()
        post_id = str(uuid.uuid4())

        with closing(connect(self.database_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM posts WHERE create_idempotency_key = ?", (key,)
            ).fetchone()
            if existing is not None:
                if existing["chat_id"] != chat_id or existing["text"] != text:
                    raise ConflictError("idempotency key was already used with another payload")
                return dict(existing), True

            connection.execute(
                """
                INSERT INTO posts
                    (id, chat_id, text, status, create_idempotency_key, created_at, updated_at)
                VALUES (?, ?, ?, 'draft', ?, ?, ?)
                """,
                (post_id, chat_id, text, key, _iso(now), _iso(now)),
            )
            self._audit(
                connection,
                "post",
                post_id,
                "post.created",
                {"chat_id": chat_id, "idempotency_key": key},
                now,
            )
            created = connection.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return dict(created), False

    def approve_post(
        self,
        *,
        post_id: Any,
        actor: Any,
        idempotency_key: Any,
        source: str = "api",
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        post_id = _require_string(post_id, "post_id", maximum=64)
        actor = _require_string(actor, "actor", maximum=200)
        key = _require_string(idempotency_key, "idempotency_key", maximum=200)
        source = _require_string(source, "source", maximum=32)
        now = self.clock()

        with closing(connect(self.database_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM approvals WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing is not None:
                if (
                    existing["post_id"] != post_id
                    or existing["actor"] != actor
                    or existing["source"] != source
                ):
                    raise ConflictError("idempotency key was already used with another payload")
                job = connection.execute(
                    "SELECT * FROM jobs WHERE post_id = ?", (post_id,)
                ).fetchone()
                return dict(existing), dict(job), True

            post = connection.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if post is None:
                raise NotFoundError("post not found")
            prior = connection.execute(
                "SELECT * FROM approvals WHERE post_id = ?", (post_id,)
            ).fetchone()
            if prior is not None:
                raise ConflictError("post is already approved with another idempotency key")
            if post["status"] != "draft":
                raise ConflictError(f"post cannot be approved from status {post['status']}")

            approval_id = str(uuid.uuid4())
            job_id = str(uuid.uuid4())
            connection.execute(
                """
                INSERT INTO approvals (id, post_id, actor, source, idempotency_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (approval_id, post_id, actor, source, key, _iso(now)),
            )
            connection.execute(
                """
                INSERT INTO jobs
                    (id, post_id, status, attempt_count, available_at, created_at, updated_at)
                VALUES (?, ?, 'queued', 0, ?, ?, ?)
                """,
                (job_id, post_id, now, _iso(now), _iso(now)),
            )
            connection.execute(
                "UPDATE posts SET status = 'approved', updated_at = ? WHERE id = ?",
                (_iso(now), post_id),
            )
            self._audit(
                connection,
                "post",
                post_id,
                "post.approved",
                {"actor": actor, "approval_id": approval_id, "source": source},
                now,
            )
            self._audit(
                connection,
                "job",
                job_id,
                "job.queued",
                {"post_id": post_id},
                now,
            )
            approval = connection.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(approval), dict(job), False

    def get_post(self, post_id: str) -> dict[str, Any]:
        with closing(connect(self.database_path)) as connection, connection:
            post = connection.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if post is None:
            raise NotFoundError("post not found")
        return dict(post)

    def get_job(self, job_id: str) -> dict[str, Any]:
        with closing(connect(self.database_path)) as connection, connection:
            job = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            raise NotFoundError("job not found")
        return dict(job)

    def list_jobs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValidationError("limit must be between 1 and 1000")
        with closing(connect(self.database_path)) as connection, connection:
            rows = connection.execute(
                "SELECT * FROM jobs ORDER BY created_at, id LIMIT ?", (limit,)
            ).fetchall()
        return [dict(item) for item in rows]
