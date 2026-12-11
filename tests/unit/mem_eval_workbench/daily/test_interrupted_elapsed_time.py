"""Regression tests for interrupted run-status finalization and SIGTERM launcher cleanup."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from mem_eval_workbench.daily import run_target_exec, runner


class InterruptedElapsedTimeTests(unittest.TestCase):
    """Tests for stale ``run-status.json`` finalization and SIGTERM interrupt hooks."""

    def test_finalize_stale_run_status_updates_running_and_preserves_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            status_path = out_dir / "run-status.json"
            status_path.write_text(
                json.dumps(
                    {
                        "started_at": "2026-12-08T15:09:59+08:00",
                        "updated_at": "2026-12-08T15:10:00+08:00",
                        "state": "running",
                        "completion_reason": "running",
                        "note": "",
                    }
                ),
                encoding="utf-8",
            )
            runner.finalize_stale_run_status(
                out_dir,
                status="interrupted",
                elapsed_seconds=1784.4,
                error="Interrupted by SIGTERM/SIGINT",
            )
            doc = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["state"], "interrupted")
            self.assertEqual(doc["completion_reason"], "interrupted")
            self.assertEqual(doc["elapsed_seconds"], 1784.4)
            self.assertNotEqual(doc["updated_at"], "2026-12-08T15:10:00+08:00")

            saved_updated = doc["updated_at"]
            runner.finalize_stale_run_status(
                out_dir,
                status="failed",
                elapsed_seconds=5.0,
                error="should not overwrite",
            )
            doc2 = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(doc2["state"], "interrupted")
            self.assertEqual(doc2["updated_at"], saved_updated)

    def test_run_launcher_with_timebox_invokes_on_interrupt_on_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            called: list[str] = []

            def _send_term() -> None:
                time.sleep(0.15)
                os.kill(os.getpid(), signal.SIGTERM)

            sender = threading.Thread(target=_send_term, daemon=True)
            sender.start()
            with self.assertRaises(KeyboardInterrupt):
                run_target_exec.run_launcher_with_timebox(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    Path(tmp),
                    on_interrupt=lambda: called.append("flushed"),
                )
            sender.join(timeout=2.0)
            self.assertEqual(called, ["flushed"])


if __name__ == "__main__":
    unittest.main()
