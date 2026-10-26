import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from template.evaluation.control.scheduler import Scheduler
from template.evaluation.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=timezone.utc)
HASH = "a" * 64


class SchedulerPauseDrainTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = RunStore(Path(self.temporary.name) / "run.sqlite3")
        self.store.register_run(
            "run-1", "b" * 64, "deployment", "1", now=NOW
        )
        self.scheduler = Scheduler(self.store, "run-1")
        self.scheduler.configure(
            max_workers=1,
            queue_limit=10,
            priority=100,
            max_attempts=2,
            now=NOW,
        )
        self.scheduler.enqueue((1, 2), payload_sha256=HASH, now=NOW)

    def tearDown(self):
        self.temporary.cleanup()

    def test_pause_blocks_claim_but_allows_inflight_to_finish(self):
        running = self.scheduler.claim(
            "worker-1", lease_seconds=30, now=NOW
        )
        self.scheduler.pause(now=NOW)
        self.assertIsNone(
            self.scheduler.claim(
                "worker-2", lease_seconds=30, now=NOW + timedelta(seconds=1)
            )
        )
        finished = self.scheduler.finish(
            running,
            status="succeeded",
            now=NOW + timedelta(seconds=2),
        )
        self.assertEqual(finished.status, "succeeded")
        self.assertEqual(self.scheduler.status().state, "paused")
        self.assertEqual(self.scheduler.status().running, 0)
        self.scheduler.resume(now=NOW + timedelta(seconds=3))
        next_job = self.scheduler.claim(
            "worker-2", lease_seconds=30, now=NOW + timedelta(seconds=4)
        )
        self.assertIsNotNone(next_job)

    def test_drain_waits_by_status_and_cancel_stops_queued_jobs(self):
        running = self.scheduler.claim(
            "worker-1", lease_seconds=30, now=NOW
        )
        self.scheduler.drain(now=NOW)
        status = self.scheduler.status()
        self.assertEqual(status.state, "draining")
        self.assertEqual(status.running, 1)
        self.assertEqual(status.queued, 1)
        self.scheduler.cancel(now=NOW + timedelta(seconds=1))
        status = self.scheduler.status()
        self.assertEqual(status.state, "cancelled")
        self.assertEqual(status.queued, 0)
        self.assertEqual(status.running, 1)
        self.assertEqual(status.cancelled, 1)
        self.scheduler.finish(
            running, status="succeeded", now=NOW + timedelta(seconds=2)
        )
        self.assertIsNone(
            self.scheduler.claim(
                "worker-2", lease_seconds=30, now=NOW + timedelta(seconds=3)
            )
        )

    def test_failed_job_does_not_retry_after_cancel(self):
        running = self.scheduler.claim(
            "worker-1", lease_seconds=30, now=NOW
        )
        self.scheduler.cancel(now=NOW)
        result = self.scheduler.finish(
            running,
            status="failed",
            failure_class="provider_error",
            now=NOW + timedelta(seconds=1),
        )
        self.assertIsNone(result.retry_job_id)
        self.assertEqual(len(self.scheduler.jobs()), 2)


if __name__ == "__main__":
    unittest.main()
