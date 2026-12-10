"""Integration tests for evalctl scheduler and campaign CLI commands."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mem_eval.storage.run_store import RunStore

ROOT = Path(__file__).resolve().parents[4]
HASH = "a" * 64


class EvalctlSchedulerTests(unittest.TestCase):
    """Verify evalctl scheduler and campaign subcommands persist expected RunStore state."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.run_store = self.root / "runtime/run_store.sqlite3"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def evalctl(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_eval.engine.workers.evalctl_commands",
                *arguments,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def initialize(self) -> dict[str, Any]:
        result = self.evalctl(
            "scheduler",
            "init",
            "--run-store",
            str(self.run_store),
            "--run-id",
            "run-1",
            "--method-fingerprint",
            HASH,
            "--deployment-id",
            "deploy-1",
            "--run-attempt-id",
            "attempt-1",
            "--max-workers",
            "2",
            "--queue-limit",
            "10",
            "--max-attempts",
            "2",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(json.loads(result.stdout))

    def test_scheduler_cli_initializes_configures_and_reports(self) -> None:
        payload = self.initialize()
        self.assertEqual(payload["state"], "running")
        self.assertEqual(payload["max_workers"], 2)
        self.assertFalse(payload["terminal"])

        changed = self.evalctl(
            "scheduler",
            "configure",
            "--run-store",
            str(self.run_store),
            "--run-id",
            "run-1",
            "--max-workers",
            "3",
            "--queue-limit",
            "20",
            "--max-attempts",
            "2",
        )
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertEqual(json.loads(changed.stdout)["max_workers"], 3)

        paused = self.evalctl(
            "scheduler",
            "pause",
            "--run-store",
            str(self.run_store),
            "--run-id",
            "run-1",
        )
        self.assertEqual(paused.returncode, 0, paused.stderr)
        self.assertEqual(json.loads(paused.stdout)["state"], "paused")

    def test_campaign_plan_and_apply_only_change_worker_budget(self) -> None:
        self.initialize()
        other_store = self.root / "other/runtime/run_store.sqlite3"
        other = RunStore(other_store)
        other.register_run("run-2", "b" * 64, "deploy-2", "1")
        other.configure_schedule(
            "run-2",
            max_workers=1,
            queue_limit=10,
            priority=50,
            max_attempts=1,
        )
        runs_file = self.root / "runs.json"
        runs_file.write_text(
            json.dumps(
                {
                    "runs": [
                        {
                            "run_id": "run-1",
                            "priority": 100,
                            "requested_workers": 4,
                            "cache_ready": True,
                            "cache_hit_estimate": 0.9,
                            "cold_cache_authorized": False,
                            "llm_gateway_url": "http://127.0.0.1:18081/v1",
                            "embedding_gateway_url": "http://127.0.0.1:18082/v1",
                        },
                        {
                            "run_id": "run-2",
                            "priority": 50,
                            "requested_workers": 4,
                            "cache_ready": False,
                            "cache_hit_estimate": None,
                            "cold_cache_authorized": False,
                            "llm_gateway_url": "http://127.0.0.1:18081/v1",
                            "embedding_gateway_url": "http://127.0.0.1:18082/v1",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        planned = self.evalctl(
            "campaign",
            "plan",
            "--runs-file",
            str(runs_file),
            "--max-active-runs",
            "2",
            "--total-workers",
            "3",
        )
        self.assertEqual(planned.returncode, 0, planned.stderr)
        plan = json.loads(planned.stdout)
        self.assertEqual(plan["per_run_workers"], {"run-1": 3})
        self.assertEqual(plan["rejected"][0]["reason"], "cache_coverage_unknown")

        plan_file = self.root / "plan.json"
        plan_file.write_text(planned.stdout, encoding="utf-8")
        applied = self.evalctl(
            "campaign",
            "apply",
            "--plan-file",
            str(plan_file),
            "--run-store",
            f"run-1={self.run_store}",
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        schedule_1 = RunStore(self.run_store).get_schedule("run-1")
        schedule_2 = other.get_schedule("run-2")
        self.assertIsNotNone(schedule_1)
        self.assertIsNotNone(schedule_2)
        if schedule_1 is not None and schedule_2 is not None:
            self.assertEqual(schedule_1.max_workers, 3)
            self.assertEqual(schedule_2.max_workers, 1)


if __name__ == "__main__":
    unittest.main()
