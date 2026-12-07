import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from template.evaluation.scripts.canonical_job_worker import (
    _RUNNING_METRICS_FLUSH_SECONDS,
    _RUNNING_METRICS_FLUSH_TURNS,
    _should_flush_running_metrics,
    _write_json,
)


class WorkerMetricsFlushTests(unittest.TestCase):
    def test_write_json_respects_fsync_flag(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "add_metrics.json"
            with patch.object(os, "fsync", wraps=os.fsync) as fsync_spy:
                _write_json(path, {"status": "running", "turns": [1]}, fsync=False, indent=None)
                self.assertEqual(fsync_spy.call_count, 0)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "running")

                _write_json(path, {"status": "completed", "turns": [1]}, fsync=True)
                self.assertEqual(fsync_spy.call_count, 1)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "completed")

    def test_running_metrics_throttle_policy(self) -> None:
        self.assertTrue(_should_flush_running_metrics(1, 0.0, 0.1))
        self.assertFalse(_should_flush_running_metrics(2, 0.1, 0.2))
        self.assertFalse(_should_flush_running_metrics(_RUNNING_METRICS_FLUSH_TURNS - 1, 0.1, 1.0))
        self.assertTrue(_should_flush_running_metrics(_RUNNING_METRICS_FLUSH_TURNS, 0.1, 1.0))
        self.assertTrue(
            _should_flush_running_metrics(2, 0.1, 0.1 + _RUNNING_METRICS_FLUSH_SECONDS)
        )


if __name__ == "__main__":
    unittest.main()
