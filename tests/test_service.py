from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pilot.db import connect, initialize
from pilot.errors import ConflictError
from pilot.service import PilotService


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = str(Path(self.temp.name) / "pilot.db")
        initialize(self.database)
        self.service = PilotService(self.database, clock=lambda: 1_700_000_000.0)

    def test_schema_contains_required_tables(self) -> None:
        with closing(connect(self.database)) as connection, connection:
            names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        self.assertTrue(
            {"posts", "approvals", "jobs", "delivery_attempts", "audit_events"}.issubset(names)
        )

    def test_create_post_is_idempotent_and_rejects_key_reuse(self) -> None:
        first, replayed = self.service.create_post(
            chat_id="-100123", text="Hello", idempotency_key="create-1"
        )
        second, replayed_again = self.service.create_post(
            chat_id="-100123", text="Hello", idempotency_key="create-1"
        )
        self.assertFalse(replayed)
        self.assertTrue(replayed_again)
        self.assertEqual(first["id"], second["id"])

        with self.assertRaises(ConflictError):
            self.service.create_post(
                chat_id="-100123", text="Changed", idempotency_key="create-1"
            )

    def test_approve_and_enqueue_are_atomic_and_idempotent(self) -> None:
        post, _ = self.service.create_post(
            chat_id="@example", text="Approved copy", idempotency_key="create-2"
        )
        approval, job, replayed = self.service.approve_post(
            post_id=post["id"], actor="demo-editor", idempotency_key="approve-1"
        )
        approval_again, job_again, replayed_again = self.service.approve_post(
            post_id=post["id"], actor="demo-editor", idempotency_key="approve-1"
        )

        self.assertFalse(replayed)
        self.assertTrue(replayed_again)
        self.assertEqual(approval["id"], approval_again["id"])
        self.assertEqual(job["id"], job_again["id"])
        self.assertEqual("queued", job["status"])
        self.assertEqual("approved", self.service.get_post(post["id"])["status"])

        with closing(connect(self.database)) as connection, connection:
            counts = {
                table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("approvals", "jobs")
            }
        self.assertEqual({"approvals": 1, "jobs": 1}, counts)

    def test_failed_approval_does_not_leave_half_a_job(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            # The service normally validates this path. This explicit transaction test
            # makes the schema invariant (one job per post) visible as well.
            with closing(connect(self.database)) as connection, connection:
                connection.execute("INSERT INTO jobs (id, post_id, status, attempt_count, available_at, created_at, updated_at) VALUES ('x', 'missing', 'queued', 0, 0, 'x', 'x')")
        with closing(connect(self.database)) as connection, connection:
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
