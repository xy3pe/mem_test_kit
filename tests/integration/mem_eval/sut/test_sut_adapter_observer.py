"""Integration tests verifying SUT observer hooks never mutate inputs or outputs."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mem_eval.sut.harness import SUTAdapter, SUTSearchOptions
from mem_eval.sut.observer import ArtifactObserver


class _Extractor:
    def __init__(self) -> None:
        self.seen: tuple[Any, Any] | None = None

    def _build_units(self, candidates: list[str], source_units: list[Any]) -> list[dict[str, str]]:
        self.seen = (candidates, source_units)
        return [{"id": "unit-1", "content": candidates[0]}]


class _KeywordExtractor:
    def __init__(self) -> None:
        self.seen: tuple[Any, Any] | None = None

    def extract(self, units: list[str], *, context: Any = None) -> list[dict[str, str]]:
        self.seen = (list(units), context)
        return [{"id": "unit-1", "content": units[0]}]


class _Storage:
    def __init__(self) -> None:
        self.calls = 0

    def recall(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.calls += 1
        return {"items": [{"unit_id": "unit-1"}]}


class _Evolver:
    def __init__(self, extractor: Any) -> None:
        self._extractor = extractor
        self.dedup_seen: list[Any] | None = None
        self.persist_seen: list[Any] | None = None

    def _dedup_batch(self, candidates: list[dict[str, str]]) -> SimpleNamespace:
        self.dedup_seen = list(candidates)
        return SimpleNamespace(
            created_ids=[candidate["id"] for candidate in candidates],
            updated_ids=[],
            superseded_ids=[],
        )

    def _persist(self, units: list[dict[str, str]]) -> list[str]:
        self.persist_seen = list(units)
        return [unit["id"] for unit in units]


class _API:
    def __init__(self) -> None:
        self.extractor: Any = _Extractor()
        self.evolver = _Evolver(self.extractor)
        self.storage = _Storage()
        self.add_calls: list[tuple[Any, ...]] = []
        self.search_calls: list[tuple[Any, ...]] = []
        self._engine = SimpleNamespace(
            _evolver=self.evolver,
            _retriever=SimpleNamespace(storage=self.storage),
            _kv=SimpleNamespace(),
        )

    def add(self, content: str, scope: Any, **kwargs: Any) -> list[dict[str, str]]:
        self.add_calls.append(
            (
                content,
                scope,
                kwargs["tags"],
                kwargs["occurred_at"],
                kwargs["metadata"],
                kwargs["identity"],
            )
        )
        # pylint: disable=protected-access
        units = self._engine._evolver._extractor._build_units([content], [])
        self._engine._evolver._dedup_batch(units)
        self._engine._evolver._persist(units)
        return units

    def search(self, query: str, context: Any, **kwargs: Any) -> SimpleNamespace:
        self.search_calls.append(
            (
                query,
                context,
                kwargs["filters"],
                kwargs["as_of"],
                kwargs["top_k"],
                kwargs["disclosure"],
                kwargs["with_trajectory"],
                kwargs["identity"],
            )
        )
        self.storage.recall(query=query)
        items = [SimpleNamespace(unit_id="unit-1", content="memory")]
        trajectory = [
            SimpleNamespace(
                stage="recall",
                channel=SimpleNamespace(value="vector"),
                candidate_count=2,
                cost_ms=2.0,
                detail={"pipeline": "retrieve"},
            ),
            SimpleNamespace(
                stage="fuse",
                channel=None,
                candidate_count=1,
                cost_ms=0.1,
                detail={},
            ),
            SimpleNamespace(
                stage="rerank",
                channel=None,
                candidate_count=1,
                cost_ms=0.2,
                detail={},
            ),
        ]
        return SimpleNamespace(items=items, trajectory=trajectory)


class _KeywordAPI(_API):
    def __init__(self) -> None:
        super().__init__()
        self.extractor = _KeywordExtractor()
        # pylint: disable=protected-access
        self._engine._evolver._extractor = self.extractor

    def add(self, content: str, scope: Any, **kwargs: Any) -> list[dict[str, str]]:
        self.add_calls.append(
            (
                content,
                scope,
                kwargs["tags"],
                kwargs["occurred_at"],
                kwargs["metadata"],
                kwargs["identity"],
            )
        )
        units = self.extractor.extract([content])
        # pylint: disable=protected-access
        self._engine._evolver._dedup_batch(units)
        self._engine._evolver._persist(units)
        return units


class SUTAdapterObserverTests(unittest.TestCase):
    def test_observer_does_not_change_add_or_search(self) -> None:
        with patch("mem_eval.sut.harness._assemble_api") as assemble:
            api = _API()
            assemble.return_value = api
            observer = ArtifactObserver()
            adapter = SUTAdapter(observer=observer)
            adapter.set_extraction_context("q1", "seed-1", turn_id="turn-1", history_id="history-1")
            units = adapter.add(
                "hello",
                "scope",
                tags=["session"],
                occurred_at=None,
                metadata={"m": "v"},
            )
            execution = adapter.search(
                "question",
                SimpleNamespace(scope="scope"),
                SUTSearchOptions(
                    filters=None,
                    as_of=None,
                    top_k=10,
                    disclosure="L2",
                    query_id="q1",
                    sample_id="q1",
                ),
            )

        self.assertEqual(units, [{"id": "unit-1", "content": "hello"}])
        self.assertEqual(api.extractor.seen, (["hello"], []))
        self.assertEqual(api.add_calls[0][:3], ("hello", "scope", ["session"]))
        self.assertEqual(api.search_calls[0][0], "question")
        self.assertEqual(execution.storage_recall_call_count, 1)
        snapshot = observer.snapshot()
        self.assertEqual(snapshot["extraction_count"], 1)
        self.assertEqual(snapshot["retrieval_count"], 1)
        self.assertEqual(snapshot["extractions"][0]["context"]["seed_key"], "seed-1")
        self.assertEqual(snapshot["extractions"][0]["context"]["turn_id"], "turn-1")
        self.assertEqual(
            {item["stage"] for item in snapshot["stages"]},
            {"extract", "dedup", "index_write", "retrieve", "merge", "rerank"},
        )
        self.assertGreaterEqual(
            snapshot["retrievals"][0]["observation"]["storage_recall_wall_ms"], 0
        )

    def test_raw_keyword_extractor_is_observed_without_changing_output(self) -> None:
        with patch("mem_eval.sut.harness._assemble_api") as assemble:
            api = _KeywordAPI()
            assemble.return_value = api
            observer = ArtifactObserver()
            adapter = SUTAdapter(observer=observer)
            adapter.set_extraction_context("q1", "seed-1", turn_id="turn-1", history_id="history-1")
            units = adapter.add(
                "hello",
                "scope",
                tags=["session"],
                occurred_at=None,
                metadata={"m": "v"},
            )

        self.assertEqual(units, [{"id": "unit-1", "content": "hello"}])
        self.assertEqual(api.extractor.seen, (["hello"], None))
        snapshot = observer.snapshot()
        self.assertEqual(snapshot["extraction_count"], 1)
        observation = snapshot["extractions"][0]["observation"]
        self.assertEqual(observation["boundary"], "extract")
        self.assertEqual(observation["candidates"], ["hello"])
        self.assertEqual(observation["memory_units"], units)


if __name__ == "__main__":
    unittest.main()
