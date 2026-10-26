from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from template.evaluation.storage.run_store import RunStore


ROOT = Path(__file__).parents[1]


class MetricsCliTests(unittest.TestCase):
    def test_one_shot_metrics_output(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            result = base / "result"
            runtime = result / "runtime"
            runtime.mkdir(parents=True)
            store = RunStore(runtime / "run_store.sqlite3")
            store.register_run(
                "run-1", "a" * 64, "deployment-1", "1"
            )
            store.configure_schedule(
                "run-1",
                max_workers=2,
                queue_limit=10,
                priority=100,
                max_attempts=1,
            )
            store.set_scheduler_state("run-1", "draining")
            (result / "EXPERIMENT_COMPLETE").touch()
            (result / "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE").touch()
            (runtime / "stage_summary.json").write_text(
                json.dumps(
                    {
                        "valid": 500,
                        "failed": [],
                        "invalid": [],
                        "missing": [],
                        "correct_at_10": 400,
                        "accuracy_at_10": 0.8,
                        "correct_at_20": 425,
                        "accuracy_at_20": 0.85,
                        "correct_at_50": 450,
                        "accuracy_at_50": 0.9,
                        "by_question_type": {
                            "single-session-user": {
                                "valid": 100,
                                "correct_at_50": 90,
                                "accuracy_at_50": 0.9,
                            }
                        },
                        "memory_retrieval_e2e_wall_ms": {
                            "count": 500,
                            "avg": 250.0,
                            "p50": 230.0,
                            "p95": 400.0,
                            "p99": 500.0,
                            "min": 100.0,
                            "max": 700.0,
                        },
                        "storage_recall_wall_ms": {
                            "count": 500,
                            "avg": 180.0,
                            "p50": 170.0,
                            "p95": 300.0,
                            "p99": 350.0,
                            "min": 80.0,
                            "max": 500.0,
                        },
                        "persisted_memory_units_per_sample": {
                            "count": 500,
                            "total": 5000,
                            "avg": 10.0,
                            "min": 1.0,
                            "max": 30.0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            nightly = base / "nightly"
            nightly.mkdir()
            (nightly / "state.json").write_text(
                json.dumps(
                    {
                        "status": "complete",
                        "commit": "a" * 40,
                        "result": str(result),
                        "run_id": "run-1",
                    }
                ),
                encoding="utf-8",
            )
            config = base / "config.env"
            config.write_text(
                "\n".join(
                    [
                        f"BASE={base}",
                        f"PYTHON_BIN={sys.executable}",
                        "BGE_PORT=65529",
                        "EXTRACT_CHAT_PORT=65530",
                        "QA_CHAT_PORT=65531",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            env = {**os.environ, "MEM2_LME_CONFIG": str(config)}
            output = subprocess.check_output(
                ["bash", str(ROOT / "metrics.sh")],
                env=env,
                text=True,
            )
            self.assertIn("valid=500/500", output)
            self.assertIn("Top50=450/500=90.00%", output)
            self.assertIn("memory_retrieval_e2e_wall_ms(primary)", output)
            self.assertIn("persisted_memory_units samples=500 total=5000", output)
            self.assertIn("gate=PASS", output)
            self.assertIn("scheduler state=draining terminal=true", output)


if __name__ == "__main__":
    unittest.main()
