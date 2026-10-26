import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from template.evaluation.control.scheduler import Scheduler
from template.evaluation.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=timezone.utc)
HASH = "a" * 64


class SchedulerTailTests(unittest.TestCase):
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
            max_attempts=1,
            now=NOW,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_normal_samples_precede_tail_samples(self):
        self.scheduler.enqueue(
            (0, 1, 2),
            payload_sha256=HASH,
            tail_sample_ids=(1,),
            now=NOW,
        )
        claimed = []
        for index in range(3):
            job = self.scheduler.claim(
                f"worker-{index}", lease_seconds=30, now=NOW
            )
            claimed.append(job.sample_id)
            self.scheduler.finish(job, status="succeeded", now=NOW)
        self.assertEqual(claimed, [0, 2, 1])


if __name__ == "__main__":
    unittest.main()
