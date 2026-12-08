"""Regression tests for interrupted run-status finalization and console elapsed-time resolution."""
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

ROOT = Path(__file__).resolve().parents[3]
for entry in (str(ROOT / "template"), str(ROOT / "local-mini8")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import daily_runner
import run as mini8_run
from evaluation.control import daily_console, daily_trigger


class InterruptedElapsedTimeTests(unittest.TestCase):
    def test_stale_running_status_uses_suite_index_elapsed_instead_of_1s(self) -> None:
        """Reproduces 2026-12-08_15-08-56 where SIGKILL left run-status.json at running (+1s)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batch_id = "2026-12-08_15-08-56"
            batch_dir = root / batch_id
            target_dir = batch_dir / "agent_memory__baseline_top50"
            target_dir.mkdir(parents=True)

            (target_dir / "run-status.json").write_text(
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
            (target_dir / "run-spec.json").write_text(
                json.dumps(
                    {
                        "target_id": "agent_memory__baseline_top50",
                        "subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "commit": "d8e0d5c38131",
                        },
                        "config_group": {"name": "baseline_top50", "primary_cutoff": 50},
                    }
                ),
                encoding="utf-8",
            )
            (batch_dir / "daily-suite-index.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_date": "2026-12-08",
                        "generated_at": "2026-12-08T15:38:48+08:00",
                        "reports": [
                            {
                                "target_id": "agent_memory__baseline_top50",
                                "output_dir": "agent_memory__baseline_top50",
                                "status": "time_boxed",
                                "exit_code": 3,
                                "elapsed_seconds": 1784.4,
                                "error": "Interrupted by SIGTERM/SIGINT",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            agg = daily_trigger._batch_sort_and_aggregate(
                batch_id,
                batch_dir,
                is_active=False,
                active_status={},
                suite_targets_by_id={},
                linked_map={},
            )
            self.assertEqual(agg["status"], "interrupted")
            self.assertEqual(agg["elapsed_seconds"], 1784)
            self.assertEqual(agg["targets"][0]["started_at"], "2026-12-08T15:09:59+08:00")
            self.assertEqual(agg["targets"][0]["finished_at"], "2026-12-08T15:39:43+08:00")

            # Explicit finished_at in newer daily-suite-index.json takes precedence.
            (batch_dir / "daily-suite-index.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_date": "2026-12-08",
                        "generated_at": "2026-12-08T15:38:48+08:00",
                        "reports": [
                            {
                                "target_id": "agent_memory__baseline_top50",
                                "output_dir": "agent_memory__baseline_top50",
                                "status": "time_boxed",
                                "exit_code": 3,
                                "elapsed_seconds": 1784.4,
                                "finished_at": "2026-12-08T15:38:48+08:00",
                                "error": "Interrupted by SIGTERM/SIGINT",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            agg_explicit = daily_trigger._batch_sort_and_aggregate(
                batch_id,
                batch_dir,
                is_active=False,
                active_status={},
                suite_targets_by_id={},
                linked_map={},
            )
            self.assertEqual(agg_explicit["targets"][0]["finished_at"], "2026-12-08T15:38:48+08:00")
            self.assertEqual(agg_explicit["elapsed_seconds"], 1729)

    def test_stale_running_status_without_suite_index_uses_runtime_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "agent_memory__baseline_top50"
            runtime_dir = target_dir / "runtime"
            runtime_dir.mkdir(parents=True)
            cache_log = runtime_dir / "cache-events.jsonl"
            cache_log.write_text("{}\n", encoding="utf-8")
            # Set mtime to 15:25:00+08:00 (901s after started_at 15:09:59+08:00)
            target_epoch = daily_trigger._parse_iso_epoch("2026-12-08T15:25:00+08:00")
            assert target_epoch is not None
            os.utime(cache_log, (target_epoch, target_epoch))

            finished = daily_trigger._resolve_target_finished_at(
                target_dir,
                {},
                {
                    "started_at": "2026-12-08T15:09:59+08:00",
                    "updated_at": "2026-12-08T15:10:00+08:00",
                    "state": "running",
                },
                is_running=False,
                started_at="2026-12-08T15:09:59+08:00",
            )
            self.assertEqual(finished, "2026-12-08T15:25:00+08:00")

    def test_daily_console_bridged_task_ignores_stale_running_updated_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports_root = root / "reports"
            batch_id = "2026-12-08_15-08-56"
            run_dir = reports_root / batch_id / "agent_memory__baseline_top50"
            run_dir.mkdir(parents=True)
            (run_dir / "run-status.json").write_text(
                json.dumps(
                    {
                        "started_at": "2026-12-08T15:09:59+08:00",
                        "updated_at": "2026-12-08T15:10:00+08:00",
                        "state": "running",
                    }
                ),
                encoding="utf-8",
            )
            (reports_root / batch_id / "daily-suite-index.json").write_text(
                json.dumps(
                    {
                        "reports": [
                            {
                                "target_id": "agent_memory__baseline_top50",
                                "output_dir": "agent_memory__baseline_top50",
                                "elapsed_seconds": 1784.4,
                                "finished_at": "2026-12-08T15:38:48+08:00",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            task_folder = root / "tasks" / "t1"
            task_folder.mkdir(parents=True)
            (task_folder / "run").symlink_to(run_dir)
            task = {
                "id": "t1",
                "status": "running",
                "started": "2026-12-08T15:09:59+08:00",
                "ended": "",
                "daily_batch_id": batch_id,
                "daily_target_id": "agent_memory__baseline_top50",
                "daily_run_dir": "agent_memory__baseline_top50",
            }
            (task_folder / "task.json").write_text(json.dumps(task), encoding="utf-8")

            updated = daily_console._inspect_daily_bridged_task(task_folder, task, reports_root)
            self.assertEqual(updated["status"], "interrupted")
            self.assertEqual(updated["ended"], "2026-12-08T15:38:48+08:00")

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
            daily_runner._finalize_stale_run_status(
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

            # Terminal status must not be clobbered.
            saved_updated = doc["updated_at"]
            daily_runner._finalize_stale_run_status(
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
                mini8_run._run_launcher_with_timebox(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    Path(tmp),
                    on_interrupt=lambda: called.append("flushed"),
                )
            sender.join(timeout=2.0)
            self.assertEqual(called, ["flushed"])


if __name__ == "__main__":
    unittest.main()
