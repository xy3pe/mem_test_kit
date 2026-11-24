import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from template.evaluation.control.scheduler import WorkerOutcome
from template.evaluation.scripts.scheduler_worker import SampleExecutor


class SchedulerWorkerCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.executor = SampleExecutor(
            SimpleNamespace(
                exp=str(root / "result"),
                run_store=str(root / "run.sqlite3"),
                artifact_root=str(root / "artifacts"),
            )
        )
        self.job = SimpleNamespace(
            run_id="run-1",
            sample_id=7,
            sample_attempt=2,
        )
        self.cleanup = Mock(return_value=())
        self.executor.lifecycle.cleanup_failed_attempt = self.cleanup

    def test_success_does_not_delete_retained_store(self):
        with patch.object(
            self.executor,
            "_execute_attempt",
            return_value=WorkerOutcome(status="succeeded"),
        ):
            outcome = self.executor.execute(self.job)

        self.assertEqual(outcome.status, "succeeded")
        self.cleanup.assert_not_called()

    def test_failed_and_blocked_attempts_delete_private_store(self):
        for status in ("failed", "blocked"):
            with self.subTest(status=status):
                self.cleanup.reset_mock()
                with patch.object(
                    self.executor,
                    "_execute_attempt",
                    return_value=WorkerOutcome(
                        status=status, failure_class=f"{status}-class"
                    ),
                ):
                    outcome = self.executor.execute(self.job)

                self.assertEqual(outcome.status, status)
                self.cleanup.assert_called_once_with(
                    run_id="run-1",
                    sample_id=7,
                    sample_attempt=2,
                    outcome_status=status,
                    failure_class=f"{status}-class",
                    backend_factory=ANY,
                )

    def test_cleanup_failure_does_not_replace_attempt_failure(self):
        self.cleanup.return_value = ({"ok": False},)
        with patch.object(
            self.executor,
            "_execute_attempt",
            return_value=WorkerOutcome(
                status="failed", failure_class="BackendError"
            ),
        ):
            outcome = self.executor.execute(self.job)

        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.failure_class, "BackendError")

    def test_unexpected_executor_error_is_cleaned_before_reraise(self):
        with patch.object(
            self.executor,
            "_execute_attempt",
            side_effect=RuntimeError("worker crashed"),
        ), self.assertRaisesRegex(RuntimeError, "worker crashed"):
            self.executor.execute(self.job)

        self.cleanup.assert_called_once_with(
            run_id="run-1",
            sample_id=7,
            sample_attempt=2,
            outcome_status="failed",
            failure_class="RuntimeError",
            backend_factory=ANY,
        )


if __name__ == "__main__":
    unittest.main()
