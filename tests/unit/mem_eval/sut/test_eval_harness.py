"""Unit tests for ``EvalHarness`` seed ingestion, querying, and scope artifact output."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mem_eval.common.contracts.dataset_types import (
    Dataset,
    DatasetQueryCase,
    DatasetScope,
    MemorySeed,
)
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.harness import SearchExecution, SUTSearchOptions


class _FakeSUT:
    def __init__(self) -> None:
        self.added: list[str] = []
        self.contexts: list[tuple[str, str]] = []

    def set_extraction_context(self, sample_id: str, seed_key: str) -> None:
        self.contexts.append((sample_id, seed_key))

    def add(
        self,
        content: str,
        scope: Any,
        *,
        tags: list[str],
        occurred_at: Any,
        metadata: Mapping[str, str],
    ) -> list[SimpleNamespace]:
        del scope, tags, occurred_at, metadata
        self.added.append(content)
        return [SimpleNamespace(id=f"unit-{len(self.added)}")]

    @staticmethod
    def search(query: str, context: Any, options: SUTSearchOptions) -> SearchExecution:
        del query, context, options
        result = SimpleNamespace(
            items=[SimpleNamespace(unit_id="unit-1", content="Ada visited Paris.")],
            trajectory=[SimpleNamespace(stage="recall", candidate_count=1, cost_ms=1.5)],
        )
        return SearchExecution(
            result=result,
            public_wall_ms=3.2,
            storage_recall_wall_ms=1.5,
            storage_recall_call_count=1,
            observation={"storage_recall_call_count": 1},
        )

    @staticmethod
    def inspect(unit_ids: list[str], scope: Any) -> list[SimpleNamespace]:
        del scope
        ts = datetime(2024, 6, 1, tzinfo=UTC)
        return [
            SimpleNamespace(id=uid, temporal=SimpleNamespace(t_message=ts, t_event=ts))
            for uid in unit_ids
        ]

    @staticmethod
    def list_units(scope: Any) -> list[dict[str, str]]:
        del scope
        return [{"id": "unit-1", "content": "Ada visited Paris."}]


class _FakeDataset(Dataset):
    name = "fake"

    def __init__(self) -> None:
        self._scope = DatasetScope(org="eval", user="u1")

    def seeds(self) -> Sequence[MemorySeed]:
        return [
            MemorySeed(
                key="seed-1",
                content="Ada visited Paris.",
                scope=self._scope,
                source_session_id="sess-1",
                answer_session_ids=("sess-1",),
            )
        ]

    def queries(self) -> Sequence[DatasetQueryCase]:
        return [
            DatasetQueryCase(
                query_id="q1",
                text="Where did Ada go?",
                scope=self._scope,
                relevant_keys={"seed-1"},
                expected_answer="Paris",
            )
        ]


class EvalHarnessTests(unittest.TestCase):
    def test_evaluate_ingests_queries_and_writes_scope_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact_dir = Path(tmp) / "artifacts"
            fake_sut = _FakeSUT()
            harness = EvalHarness(artifact_dir=artifact_dir, sut=fake_sut)
            outcomes = harness.evaluate(_FakeDataset(), concurrency=1)

            self.assertEqual(len(outcomes), 1)
            outcome = outcomes[0]
            self.assertEqual(outcome.query_id, "q1")
            self.assertEqual(outcome.ranked_unit_ids, ["unit-1"])
            self.assertEqual(outcome.relevant_unit_ids, {"unit-1"})
            self.assertEqual(outcome.context_session_ids, [["sess-1"]])
            self.assertEqual(outcome.context_dates, ["2024-06-01T00:00:00+00:00"])

            manifest = json.loads(
                (artifact_dir / "artifact_manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["query_ids"], ["q1"])
            self.assertEqual(manifest["persisted_memory_unit_count"], 1)
            self.assertIn("persisted_memory_units.json", manifest["files"])

    def test_hydrate_history_state_restores_provenance(self) -> None:
        harness = EvalHarness(sut=_FakeSUT())
        harness.hydrate_history_state(
            key2ids={"seed-1": ["unit-1"]},
            key_sessions={"seed-1": ["sess-1"]},
        )
        outcome = harness.run_query(_FakeDataset().queries()[0])
        self.assertEqual(outcome.relevant_unit_ids, {"unit-1"})
        self.assertEqual(outcome.context_session_ids, [["sess-1"]])

    def test_concurrent_scopes_keep_isolated_provenance(self) -> None:
        sut = _BarrierSUT(parties=2)
        outcomes = EvalHarness(sut=sut).evaluate(_TwoScopeDataset(), concurrency=2)
        by_query = {outcome.query_id: outcome for outcome in outcomes}
        self.assertEqual(by_query["qa"].relevant_unit_ids, {"u-a/s1"})
        self.assertEqual(by_query["qb"].relevant_unit_ids, {"u-b/s1"})
        self.assertEqual(by_query["qa"].context_session_ids, [["sess-a"]])
        self.assertEqual(by_query["qb"].context_session_ids, [["sess-b"]])


class _BarrierSUT:
    """Fake SUT forcing both scopes to finish ingest before either one queries."""

    def __init__(self, parties: int) -> None:
        self._barrier = threading.Barrier(parties, timeout=10)

    @staticmethod
    def set_extraction_context(sample_id: str, seed_key: str) -> None:
        del sample_id, seed_key

    @staticmethod
    def add(
        content: str,
        scope: Any,
        *,
        tags: list[str],
        occurred_at: Any,
        metadata: Mapping[str, str],
    ) -> list[SimpleNamespace]:
        del content, tags, occurred_at, metadata
        return [SimpleNamespace(id=f"u-{scope.user}/s1")]

    def search(self, query: str, context: Any, options: SUTSearchOptions) -> SearchExecution:
        del query, options
        self._barrier.wait()
        unit_id = f"u-{context.scope.user}/s1"
        result = SimpleNamespace(
            items=[SimpleNamespace(unit_id=unit_id, content="x")],
            trajectory=[],
        )
        return SearchExecution(
            result=result,
            public_wall_ms=1.0,
            storage_recall_wall_ms=0.5,
            storage_recall_call_count=1,
            observation={},
        )

    @staticmethod
    def inspect(unit_ids: list[str], scope: Any) -> list[SimpleNamespace]:
        del unit_ids, scope
        return []


class _TwoScopeDataset(Dataset):
    name = "two-scope"

    def seeds(self) -> Sequence[MemorySeed]:
        return [
            MemorySeed(
                key=f"{user}/s1",
                content=f"fact {user}",
                scope=DatasetScope(org="eval", user=user),
                source_session_id=f"sess-{user}",
            )
            for user in ("a", "b")
        ]

    def queries(self) -> Sequence[DatasetQueryCase]:
        return [
            DatasetQueryCase(
                query_id=f"q{user}",
                text="?",
                scope=DatasetScope(org="eval", user=user),
                relevant_keys={f"{user}/s1"},
            )
            for user in ("a", "b")
        ]


if __name__ == "__main__":
    unittest.main()
