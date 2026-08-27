from __future__ import annotations

import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pilot.db import connect, initialize
from pilot.service import PilotService
from pilot.transports import DryRunTransport, TransportError
from pilot.worker import JobWorker


class FakeClock:
    def __init__(self, value: float) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class AlwaysFailTransport:
    name = "always-fail"

    def send(self, *, chat_id: str, text: str, idempotency_key: str):
        raise TransportError("simulated failure")


class RateLimitedTransport:
    name = "rate-limited"

    def send(self, *, chat_id: str, text: str, idempotency_key: str):
        raise TransportError("rate limited", retry_after_seconds=120)


class WorkerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = str(Path(self.temp.name) / "pilot.db")
        initialize(self.database)
        self.clock = FakeClock(1000.0)
        service = PilotService(self.database, clock=self.clock)
        self.post, _ = service.create_post(
            chat_id="-100999", text="Ship me", idempotency_key="post-1"
        )
        _, self.job, _ = service.approve_post(
            post_id=self.post["id"], actor="qa", idempotency_key="approval-1"
        )

    def _job_row(self):
        with closing(connect(self.database)) as connection, connection:
            return dict(connection.execute("SELECT * FROM jobs WHERE id = ?", (self.job["id"],)).fetchone())

    def test_dry_run_delivers_and_records_attempt(self) -> None:
        worker = JobWorker(self.database, DryRunTransport(), clock=self.clock)
        result = worker.run_once()
        self.assertEqual("succeeded", result["outcome"])
        self.assertEqual("succeeded", self._job_row()["status"])
        with closing(connect(self.database)) as connection, connection:
            attempt = dict(connection.execute("SELECT * FROM delivery_attempts").fetchone())
            post_status = connection.execute(
                "SELECT status FROM posts WHERE id = ?", (self.post["id"],)
            ).fetchone()[0]
        self.assertEqual("succeeded", attempt["status"])
        self.assertEqual("dry-run", attempt["transport"])
        self.assertEqual("delivered", post_status)

    def test_retry_schedule_is_1_5_30_minutes_then_dead(self) -> None:
        worker = JobWorker(
            self.database,
            AlwaysFailTransport(),
            retry_delays=(60, 300, 1800),
            clock=self.clock,
        )

        result = worker.run_once()
        self.assertEqual("retry", result["outcome"])
        self.assertEqual(1060.0, self._job_row()["available_at"])
        self.clock.value = 1059.0
        self.assertFalse(worker.run_once()["processed"])

        self.clock.value = 1060.0
        worker.run_once()
        self.assertEqual(1360.0, self._job_row()["available_at"])

        self.clock.value = 1360.0
        worker.run_once()
        self.assertEqual(3160.0, self._job_row()["available_at"])

        self.clock.value = 3160.0
        final = worker.run_once()
        self.assertEqual("dead", final["outcome"])
        self.assertEqual(4, self._job_row()["attempt_count"])
        with closing(connect(self.database)) as connection, connection:
            attempts = connection.execute("SELECT status FROM delivery_attempts ORDER BY attempt_no").fetchall()
            post_status = connection.execute(
                "SELECT status FROM posts WHERE id = ?", (self.post["id"],)
            ).fetchone()[0]
        self.assertEqual(["failed"] * 4, [row[0] for row in attempts])
        self.assertEqual("failed", post_status)

    def test_transport_retry_after_is_a_floor_for_backoff(self) -> None:
        worker = JobWorker(
            self.database,
            RateLimitedTransport(),
            retry_delays=(60, 300, 1800),
            clock=self.clock,
        )
        result = worker.run_once()
        self.assertEqual("retry", result["outcome"])
        self.assertEqual(120, result["transport_retry_after_seconds"])
        self.assertEqual(1120.0, self._job_row()["available_at"])


if __name__ == "__main__":
    unittest.main()
