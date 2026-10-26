import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from template.evaluation.control.scheduler import (
    Scheduler,
    SchedulerQueueFull,
)
from template.evaluation.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=timezone.utc)
HASH = "a" * 64


class SchedulerBackpressureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = RunStore(Path(self.temporary.name) / "run.sqlite3")
        self.store.register_run(
            "run-1", "b" * 64, "deployment", "1", now=NOW
        )
        self.scheduler = Scheduler(self.store, "run-1")
        self.scheduler.configure(
            max_workers=1,
            queue_limit=2,
            priority=100,
            max_attempts=1,
            now=NOW,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_queue_limit_counts_queued_and_running_jobs(self):
        self.scheduler.enqueue((1, 2), payload_sha256=HASH, now=NOW)
        with self.assertRaises(SchedulerQueueFull):
            self.scheduler.enqueue((3,), payload_sha256=HASH, now=NOW)
        claimed = self.scheduler.claim(
            "worker-1", lease_seconds=30, now=NOW
        )
        self.assertIsNotNone(claimed)
        with self.assertRaises(SchedulerQueueFull):
            self.scheduler.enqueue((3,), payload_sha256=HASH, now=NOW)
        self.scheduler.finish(
            claimed, status="succeeded", now=NOW
        )
        created = self.scheduler.enqueue((3,), payload_sha256=HASH, now=NOW)
        self.assertEqual(created.created, 1)


if __name__ == "__main__":
    unittest.main()
