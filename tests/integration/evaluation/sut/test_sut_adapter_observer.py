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


class _Storage:
    def __init__(self):
        self.calls = 0

    def recall(self, **kwargs):
        self.calls += 1
        return {"items": [{"unit_id": "unit-1"}]}


class _API:
    def __init__(self):
        self.extractor = _Extractor()
        self.storage = _Storage()
        self.add_calls = []
        self.search_calls = []
        self.api = self
        self._engine = SimpleNamespace(
            _evolver=SimpleNamespace(_extractor=self.extractor),
            _retriever=SimpleNamespace(storage=self.storage),
        )

    def add(self, content, scope, *, tags, occurred_at, metadata, identity):
        self.add_calls.append((content, scope, tags, occurred_at, metadata, identity))
        return self._engine._evolver._extractor._build_units([content], [])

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
        return SimpleNamespace(items=items, trajectory=[{"stage": "recall"}])


class SUTAdapterObserverTests(unittest.TestCase):
    def test_observer_does_not_change_add_or_search(self) -> None:
        with patch("template.evaluation.sut.harness.build_kernel") as build:
            api = _API()
            build.return_value = SimpleNamespace(api=api)
            observer = ArtifactObserver()
            adapter = SUTAdapter(observer=observer)
            adapter.set_extraction_context("q1", "seed-1")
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
        self.assertEqual(
            snapshot["retrievals"][0]["observation"]["storage_recall_wall_ms"] >= 0,
            True,
        )


if __name__ == "__main__":
    unittest.main()
