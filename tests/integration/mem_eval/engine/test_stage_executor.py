"""Integration tests for StageExecutor checkpointing, corruption checks, and RunDoctor."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mem_eval.engine.doctor import RunDoctor
from mem_eval.engine.stage_executor import (
    StageCorruption,
    StageExecutionRequest,
    StageExecutionResult,
    StageExecutor,
)
from mem_eval.engine.stage_graph import longmemeval_stage_graph
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore

HASH = "a" * 64


class StageExecutorTests(unittest.TestCase):
    """Verify fenced stage checkpointing, reopen skip, tamper detection, and doctor repair."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.run_store = RunStore(root / "run.sqlite3")
        self.artifacts = ArtifactStore(root / "artifacts")
        self.graph = longmemeval_stage_graph((10, 20))
        self.executor = StageExecutor(self.run_store, self.artifacts, "worker-1")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def execute_ingest(
        self,
        handler: Callable[[], Any],
        input_hash: str = HASH,
    ) -> StageExecutionResult:
        request = StageExecutionRequest(
            graph=self.graph,
            stage_name="sample.ingest",
            run_id="run-1",
            sample_id=3,
            sample_attempt=1,
            input_sha256=input_hash,
        )
        return self.executor.execute(request, handler)

    def test_completed_stage_is_skipped_after_reopen(self) -> None:
        calls: list[int] = []
        first = self.execute_ingest(lambda: calls.append(1) or {"keys": ["id-1"]})
        reopened = StageExecutor(
            RunStore(self.run_store.database_path),
            ArtifactStore(self.artifacts.root),
            "worker-2",
        )
        request = StageExecutionRequest(
            graph=self.graph,
            stage_name="sample.ingest",
            run_id="run-1",
            sample_id=3,
            sample_attempt=1,
            input_sha256=HASH,
        )
        second = reopened.execute(request, lambda: calls.append(2))
        self.assertFalse(first.skipped)
        self.assertTrue(second.skipped)
        self.assertEqual(second.payload, first.payload)
        self.assertEqual(calls, [1])

    def test_stage_order_preserves_declared_answer_cutoff_order(self) -> None:
        graph = longmemeval_stage_graph((50, 10, 20))
        answers = [node.name for node in graph.ordered_nodes() if node.name.startswith("answer@")]
        self.assertEqual(answers, ["answer@50", "answer@10", "answer@20"])

    def test_failed_stage_is_retried_under_new_lease(self) -> None:
        def _boom() -> None:
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.execute_ingest(_boom)
        state = self.run_store.list_stage_states("run-1")[0]
        self.assertEqual(state.stage_name, "sample.ingest")
        self.assertEqual(state.status.value, "failed")
        retry = self.execute_ingest(lambda: {"ok": True})
        self.assertFalse(retry.skipped)
        self.assertEqual(retry.payload, {"ok": True})

    def test_corrupt_artifact_fails_closed(self) -> None:
        result = self.execute_ingest(lambda: {"ok": True})
        self.assertIsNotNone(result.artifact)
        if result.artifact is not None:
            path = self.artifacts.root / result.artifact.path
            path.write_bytes(b"tampered")
        with self.assertRaises(StageCorruption):
            self.execute_ingest(lambda: {"should": "not run"})

    def test_changed_input_hash_fails_closed_for_completed_stage(self) -> None:
        self.execute_ingest(lambda: {"ok": True})
        with self.assertRaises(StageCorruption):
            self.execute_ingest(lambda: {"ok": False}, input_hash="b" * 64)

    def test_doctor_repairs_deleted_projection_without_artifact_change(self) -> None:
        result = self.execute_ingest(lambda: {"ok": True})
        if result.artifact is None:
            self.fail("expected stage artifact")
        artifact_path = self.artifacts.root / result.artifact.path
        before = artifact_path.read_bytes()
        with sqlite3.connect(self.run_store.database_path) as connection:
            connection.execute("DELETE FROM stage_states")
        report = RunDoctor(self.run_store, ArtifactStore(self.artifacts.root)).diagnose("run-1")
        self.assertFalse(report.ok)
        repaired = RunDoctor(self.run_store, ArtifactStore(self.artifacts.root)).diagnose(
            "run-1", repair_projection=True
        )
        self.assertTrue(repaired.projection_rebuilt)
        self.assertEqual(len(self.run_store.list_stage_states("run-1")), 1)
        self.assertEqual(artifact_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
