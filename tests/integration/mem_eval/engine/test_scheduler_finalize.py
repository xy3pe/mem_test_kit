"""Integration tests for end-to-end experiment finalization gating."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.engine.finalize import (
    FinalizeError,
    FinalizeExperimentRequest,
    finalize_experiment,
)
from mem_eval.engine.scheduler import Scheduler, SchedulerPolicy
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore

HASH = "a" * 64


class SchedulerFinalizeTests(unittest.TestCase):
    """Verify summary, verification, freeze ordering, and fail-closed markers."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.experiment = self.root / "result"
        self.runtime = self.experiment / "runtime"
        self.runtime.mkdir(parents=True)
        (self.runtime / "manifest.txt").write_text("manifest\n", encoding="utf-8")
        (self.runtime / "code_hashes.txt").write_text("code\n", encoding="utf-8")
        self.dataset = self.root / "dataset.json"
        self.dataset.write_text(
            json.dumps([{"question_type": "single-session-user"}]),
            encoding="utf-8",
        )
        self.state = self.root / "state.json"
        self.store = RunStore(self.runtime / "run_store.sqlite3")
        self.artifacts = ArtifactStore(self.experiment / "artifacts")

    def _finish_run(self) -> None:
        self.store.register_run("run-1", HASH, "deployment-1", "1")
        scheduler = Scheduler(self.store, "run-1")
        scheduler.configure(
            SchedulerPolicy(
                max_workers=1,
                queue_limit=10,
                priority=100,
                max_attempts=1,
            )
        )
        scheduler.enqueue((0,), payload_sha256=HASH)
        job = scheduler.claim("worker-1", lease_seconds=60)
        if job is None:
            self.fail("expected claimed job")
        scheduler.finish(job, status="succeeded")
        scheduler.drain()

    @staticmethod
    def _summary(
        exp: Path,
        dataset: Path,
        samples: tuple[int, ...],
        run_id: str,
        *,
        tasks: tuple[Any, ...] = (),
    ) -> dict[str, Any]:
        _ = (dataset, samples, run_id, tasks)
        payload = {
            "valid": 1,
            "failed": [],
            "blocked": [],
            "invalid": [],
            "missing": [],
        }
        (exp / "runtime" / "stage_summary.json").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )
        return payload

    @staticmethod
    def _freeze(exp: Path, samples: tuple[int, ...]) -> dict[str, Any]:
        _ = samples
        payload = {"canonical_samples": 1, "samples": []}
        (exp / "runtime" / "canonical_artifact_manifest.json").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )
        return payload

    def _mark_completed(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        _ = (args, kwargs)
        self.store.set_run_status("run-1", "completed")
        return {"run_id": "run-1", "samples": 1}

    def _finalize(self) -> Mapping[str, Any]:
        request = FinalizeExperimentRequest(
            run_id="run-1",
            expected_sample_ids=(0,),
            experiment_root=self.experiment,
            dataset_path=self.dataset,
            state_path=self.state,
            commit="b" * 40,
            deployment="deployment-1",
            workers=1,
            poll_seconds=0.01,
        )
        return finalize_experiment(self.store, self.artifacts, request)

    def test_success_requires_summary_verification_and_freeze_before_markers(self) -> None:
        self._finish_run()
        with (
            patch(
                "mem_eval.engine.finalize.finalize.summarize_run",
                side_effect=self._summary,
            ),
            patch(
                "mem_eval.engine.finalize.finalize.verify_completed_run",
                return_value={"ok": True},
            ),
            patch(
                "mem_eval.engine.finalize.finalize.freeze_canonical_artifacts",
                side_effect=self._freeze,
            ),
            patch(
                "mem_eval.engine.finalize.finalize.finalize_run",
                side_effect=self._mark_completed,
            ),
        ):
            payload = self._finalize()

        self.assertEqual(payload["canonical_samples"], 1)
        self.assertTrue((self.experiment / "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE").is_file())
        self.assertTrue((self.experiment / "EXPERIMENT_COMPLETE").is_file())
        self.assertFalse((self.experiment / "EXPERIMENT_FAILED").exists())
        self.assertTrue((self.runtime / "final_hashes.txt").is_file())
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))["status"], "complete")
        run = self.store.get_run("run-1")
        self.assertIsNotNone(run)
        if run is not None:
            self.assertEqual(run.status, "completed")

    def test_retry_that_eventually_succeeds_can_finalize(self) -> None:
        self.store.register_run("run-1", HASH, "deployment-1", "1")
        scheduler = Scheduler(self.store, "run-1")
        scheduler.configure(
            SchedulerPolicy(
                max_workers=1,
                queue_limit=10,
                priority=100,
                max_attempts=2,
            )
        )
        scheduler.enqueue((0,), payload_sha256=HASH)
        first = scheduler.claim("worker-1", lease_seconds=60)
        if first is None:
            self.fail("expected first claimed job")
        retry = scheduler.finish(first, status="failed")
        self.assertIsNotNone(retry.retry_job_id)
        second = scheduler.claim("worker-2", lease_seconds=60)
        if second is None:
            self.fail("expected retry claimed job")
        scheduler.finish(second, status="succeeded")
        scheduler.drain()
        self.assertEqual(scheduler.status().failed, 1)
        self.assertEqual(scheduler.status().succeeded, 1)

        with (
            patch(
                "mem_eval.engine.finalize.finalize.summarize_run",
                side_effect=self._summary,
            ),
            patch(
                "mem_eval.engine.finalize.finalize.verify_completed_run",
                return_value={"ok": True},
            ),
            patch(
                "mem_eval.engine.finalize.finalize.freeze_canonical_artifacts",
                side_effect=self._freeze,
            ),
            patch(
                "mem_eval.engine.finalize.finalize.finalize_run",
                side_effect=self._mark_completed,
            ),
        ):
            payload = self._finalize()

        self.assertEqual(payload["canonical_samples"], 1)
        self.assertTrue((self.experiment / "EXPERIMENT_COMPLETE").is_file())
        self.assertFalse((self.experiment / "EXPERIMENT_FAILED").exists())

    def test_latest_unsuccessful_attempt_blocks_before_summary(self) -> None:
        self.store.register_run("run-1", HASH, "deployment-1", "1")
        scheduler = Scheduler(self.store, "run-1")
        scheduler.configure(
            SchedulerPolicy(
                max_workers=1,
                queue_limit=10,
                priority=100,
                max_attempts=1,
            )
        )
        scheduler.enqueue((0,), payload_sha256=HASH)
        job = scheduler.claim("worker-1", lease_seconds=60)
        if job is None:
            self.fail("expected claimed job")
        scheduler.finish(job, status="failed")
        scheduler.drain()

        with (
            patch("mem_eval.engine.finalize.finalize.summarize_run") as summary,
            patch("mem_eval.engine.finalize.finalize.freeze_canonical_artifacts") as freeze,
            patch("mem_eval.engine.finalize.finalize.finalize_run") as finalize_run,
            self.assertRaises(FinalizeError),
        ):
            self._finalize()

        summary.assert_not_called()
        freeze.assert_not_called()
        finalize_run.assert_not_called()
        self.assertTrue((self.experiment / "EXPERIMENT_FAILED").is_file())
        self.assertFalse((self.experiment / "EXPERIMENT_COMPLETE").exists())

    def test_incomplete_summary_fails_closed_without_completion_marker(self) -> None:
        self._finish_run()
        with (
            patch(
                "mem_eval.engine.finalize.finalize.summarize_run",
                return_value={
                    "valid": 0,
                    "failed": [],
                    "blocked": [],
                    "invalid": [],
                    "missing": [0],
                },
            ),
            patch("mem_eval.engine.finalize.finalize.finalize_run") as finalize_run,
            self.assertRaises(FinalizeError),
        ):
            self._finalize()

        finalize_run.assert_not_called()
        self.assertTrue((self.experiment / "EXPERIMENT_FAILED").is_file())
        self.assertFalse((self.experiment / "EXPERIMENT_COMPLETE").exists())
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))["status"], "failed")
        run = self.store.get_run("run-1")
        self.assertIsNotNone(run)
        if run is not None:
            self.assertEqual(run.status, "failed")


if __name__ == "__main__":
    unittest.main()
