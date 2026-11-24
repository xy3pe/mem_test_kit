import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from template.evaluation.control.history_query_scheduler import (
    HistoryQueryScheduler,
    HistoryQueryWorkerOutcome,
    HistoryQueryWorkerPool,
)
from template.evaluation.storage.evaluation_jobs import EvaluationJobStore
from template.evaluation.storage.run_store import RunStore
from tests.integration.evaluation.storage.test_evaluation_jobs import selected_bundle


NOW = datetime(2026, 11, 12, tzinfo=timezone.utc)


class HistoryQuerySchedulerTests(unittest.TestCase):
    def test_worker_builds_one_history_then_runs_queries(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory) / "run.sqlite3")
            store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            scheduler = HistoryQueryScheduler("run-1", EvaluationJobStore(store))
            self.assertEqual(scheduler.enqueue_bundle(selected_bundle(), now=NOW), 3)
            seen = []

            def execute(job):
                seen.append(job.kind)
                return HistoryQueryWorkerOutcome("succeeded")

            result = HistoryQueryWorkerPool(
                scheduler,
                execute,
                workers=1,
                lease_seconds=30,
                poll_seconds=0.01,
            ).run()
            self.assertEqual(seen, ["history_build", "query_eval", "query_eval"])
            self.assertEqual(result.succeeded, 3)
            self.assertTrue(scheduler.status().terminal)


if __name__ == "__main__":
    unittest.main()
