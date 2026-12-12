"""Concurrency regression tests for ``SUTAdapter.search`` storage.recall instrumentation."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mem_eval.sut.harness import SUTAdapter, SUTSearchOptions


class _Storage:
    @staticmethod
    def recall(query: str) -> list[str]:
        time.sleep(0.02)
        return [f"hit:{query}"]


class _Api:
    def __init__(self) -> None:
        self._engine = SimpleNamespace(_retriever=SimpleNamespace(storage=_Storage()))

    def search(self, query: str, context: Any, *, identity: Any, **kwargs: Any) -> Any:
        del context, identity, kwargs
        self._engine._retriever.storage.recall(query)  # pylint: disable=protected-access
        return SimpleNamespace(items=[], trajectory=[])


def _options(query_id: str) -> SUTSearchOptions:
    return SUTSearchOptions(
        filters=None, as_of=None, top_k=5, disclosure=None, query_id=query_id, sample_id="s"
    )


def test_concurrent_searches_keep_recall_attribution_and_restore_original() -> None:
    api = _Api()
    storage = api._engine._retriever.storage  # pylint: disable=protected-access
    original = storage.recall
    with patch("mem_eval.sut.harness._assemble_api", return_value=api):
        adapter = SUTAdapter()
    start = threading.Barrier(8, timeout=10)

    def run(index: int) -> Any:
        start.wait()
        context = SimpleNamespace(scope={"user": f"u{index}"})
        return adapter.search(f"q{index}", context, _options(f"q{index}"))

    with ThreadPoolExecutor(max_workers=8) as pool:
        executions = list(pool.map(run, range(8)))

    for index, execution in enumerate(executions):
        assert execution.storage_recall_call_count == 1
        assert execution.observation["storage_recall_output"] == [f"hit:q{index}"]
        assert execution.storage_recall_wall_ms > 0
    assert storage.recall == original
