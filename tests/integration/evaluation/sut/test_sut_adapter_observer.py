import unittest
from types import SimpleNamespace
from unittest.mock import patch

from template.evaluation.sut.harness import SUTAdapter
from template.evaluation.sut.observer import ArtifactObserver


class _Extractor:
    def __init__(self):
        self.seen = None

    def _build_units(self, candidates, source_units):
        self.seen = (candidates, source_units)
        return [{"id": "unit-1", "content": candidates[0]}]


class _KeywordExtractor:
    def __init__(self):
        self.seen = None

    def extract(self, units, *, context=None):
        self.seen = (list(units), context)
        return [{"id": "unit-1", "content": units[0]}]


class _Storage:
    def __init__(self):
        self.calls = 0

    def recall(self, **kwargs):
        self.calls += 1
        return {"items": [{"unit_id": "unit-1"}]}


class _Evolver:
    def __init__(self, extractor):
        self._extractor = extractor
        self.dedup_seen = None
        self.persist_seen = None

    def _dedup_batch(self, candidates):
        self.dedup_seen = list(candidates)
        return SimpleNamespace(
            created_ids=[candidate["id"] for candidate in candidates],
            updated_ids=[],
            superseded_ids=[],
        )

    def _persist(self, units):
        self.persist_seen = list(units)
        return [unit["id"] for unit in units]


class _API:
    def __init__(self):
        self.extractor = _Extractor()
        self.evolver = _Evolver(self.extractor)
        self.storage = _Storage()
        self.add_calls = []
        self.search_calls = []
        self._engine = SimpleNamespace(
            _evolver=self.evolver,
            _retriever=SimpleNamespace(storage=self.storage),
            _kv=SimpleNamespace(),
        )

    def add(self, content, scope, *, tags, occurred_at, metadata, identity):
        self.add_calls.append((content, scope, tags, occurred_at, metadata, identity))
        units = self._engine._evolver._extractor._build_units([content], [])
        self._engine._evolver._dedup_batch(units)
        self._engine._evolver._persist(units)
        return units

    def search(
        self,
        query,
        context,
        *,
        filters,
        as_of,
        top_k,
        disclosure,
        with_trajectory,
        identity,
    ):
        self.search_calls.append(
            (query, context, filters, as_of, top_k, disclosure, with_trajectory, identity)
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
    def __init__(self):
        super().__init__()
        self.extractor = _KeywordExtractor()
        self._engine._evolver._extractor = self.extractor

    def add(self, content, scope, *, tags, occurred_at, metadata, identity):
        self.add_calls.append((content, scope, tags, occurred_at, metadata, identity))
        units = self.extractor.extract([content])
        self._engine._evolver._dedup_batch(units)
        self._engine._evolver._persist(units)
        return units


class SUTAdapterObserverTests(unittest.TestCase):
    def test_observer_does_not_change_add_or_search(self) -> None:
        with patch("template.evaluation.sut.harness.assemble") as assemble:
            api = _API()
            assemble.return_value = api
            observer = ArtifactObserver()
            adapter = SUTAdapter(observer=observer)
            adapter.set_extraction_context(
                "q1", "seed-1", turn_id="turn-1", history_id="history-1"
            )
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
                filters=None,
                as_of=None,
                top_k=10,
                disclosure="L2",
                query_id="q1",
                sample_id="q1",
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
        self.assertEqual(
            snapshot["retrievals"][0]["observation"]["storage_recall_wall_ms"] >= 0,
            True,
        )

    def test_raw_keyword_extractor_is_observed_without_changing_output(self) -> None:
        with patch("template.evaluation.sut.harness.assemble") as assemble:
            api = _KeywordAPI()
            assemble.return_value = api
            observer = ArtifactObserver()
            adapter = SUTAdapter(observer=observer)
            adapter.set_extraction_context(
                "q1", "seed-1", turn_id="turn-1", history_id="history-1"
            )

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
