"""Integration concurrency stress test for 64 isolated native stores over HTTP."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import threading
import unittest
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import AddRequest, SearchRequest, SUTScope
from mem_eval.sut.http_client import HTTPMemorySUT
from mem_eval.sut.http_service import make_server
from mem_eval.sut.service_backend import NativeSUTBackend, NativeSUTConfig

STORE_COUNT = 64


class ConcurrentFixtureEngine:
    add_barrier = threading.Barrier(STORE_COUNT)
    search_barrier = threading.Barrier(STORE_COUNT)
    provider_barrier = threading.Barrier(STORE_COUNT)
    stats_lock = threading.Lock()
    active_adds = 0
    peak_active_adds = 0
    active_provider_calls = 0
    peak_provider_calls = 0

    def __init__(
        self,
        directory: Path,
        semantics: Mapping[str, Any],
        provider: Mapping[str, str],
        observe: Callable[..., Any],
    ) -> None:
        del directory, semantics, provider
        self.observe = observe
        self.requests: dict[str, str] = {}
        self.state_lock = threading.Lock()

    @classmethod
    def reset(cls) -> None:
        cls.add_barrier = threading.Barrier(STORE_COUNT)
        cls.search_barrier = threading.Barrier(STORE_COUNT)
        cls.provider_barrier = threading.Barrier(STORE_COUNT)
        cls.active_adds = 0
        cls.peak_active_adds = 0
        cls.active_provider_calls = 0
        cls.peak_provider_calls = 0

    @classmethod
    def enter_add(cls) -> None:
        with cls.stats_lock:
            cls.active_adds += 1
            cls.peak_active_adds = max(cls.peak_active_adds, cls.active_adds)

    @classmethod
    def leave_add(cls) -> None:
        with cls.stats_lock:
            cls.active_adds -= 1

    @classmethod
    def enter_provider(cls) -> None:
        with cls.stats_lock:
            cls.active_provider_calls += 1
            cls.peak_provider_calls = max(cls.peak_provider_calls, cls.active_provider_calls)

    @classmethod
    def leave_provider(cls) -> None:
        with cls.stats_lock:
            cls.active_provider_calls -= 1

    async def _observe_from_thread(self, *, work_kind: str, tokens: int, store_id: str) -> None:
        await asyncio.to_thread(
            self._provider_attempt,
            work_kind=work_kind,
            tokens=tokens,
            store_id=store_id,
        )

    def _provider_attempt(self, *, work_kind: str, tokens: int, store_id: str) -> None:
        type(self).enter_provider()
        try:
            type(self).provider_barrier.wait(timeout=10)
            self.observe(
                work_kind=work_kind,
                state="succeeded",
                duration_ms=1.0,
                usage_status="observed",
                usage={"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens},
                metadata={"store_hint": store_id},
            )
        finally:
            type(self).leave_provider()

    def add(self, store_id: str, request_id: str, event: Mapping[str, Any]) -> list[str]:
        type(self).enter_add()
        try:
            type(self).add_barrier.wait(timeout=10)
            with self.state_lock:
                self.requests[store_id] = request_id
            asyncio.run(
                self._observe_from_thread(
                    work_kind="embedding",
                    tokens=len(event["content"]),
                    store_id=store_id,
                )
            )
            return [request_id]
        finally:
            type(self).leave_add()

    @staticmethod
    def complete(store_id: str) -> dict[str, Any]:
        del store_id
        return {"degraded": False, "completion_semantics": "fixture_atomic_add"}

    def search(self, store_id: str, question: str, top_n: int) -> dict[str, Any]:
        del question, top_n
        type(self).search_barrier.wait(timeout=10)
        with self.state_lock:
            request_id = self.requests[store_id]
        asyncio.run(
            self._observe_from_thread(
                work_kind="native_retrieval",
                tokens=3,
                store_id=store_id,
            )
        )
        return {
            "data": [
                {
                    "id": request_id,
                    "content": "fixture result",
                    "score": 1.0,
                    "source_ids": [request_id],
                }
            ]
        }

    @staticmethod
    def close() -> None:
        return None


def _measure_peak_intervals(intervals: list[tuple[int, int]]) -> int:
    events = sorted(
        [(started, 1) for started, _ in intervals] + [(finished, -1) for _, finished in intervals],
        key=lambda item: (item[0], item[1]),
    )
    active = 0
    peak = 0
    for _, delta in events:
        active += delta
        peak = max(peak, active)
    return peak


class NativeConcurrencyTests(unittest.TestCase):
    def test_64_stores_execute_through_http_with_exact_observation_attribution(self) -> None:
        ConcurrentFixtureEngine.reset()
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.dict(
                "mem_eval.sut.service_backend.NATIVE_ENGINES",
                {"mnemotree": ConcurrentFixtureEngine},
            ),
        ):
            root = Path(temporary)
            backend = NativeSUTBackend(
                NativeSUTConfig(
                    kind="mnemotree",
                    source_root=root,
                    root=root,
                    embedding_url="http://fixture",
                    embedding_token="local",
                    verify=False,
                )
            )
            server = make_server(backend, token="fixture-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            endpoint = f"http://127.0.0.1:{server.server_port}"
            try:
                scopes = self._run_concurrent_workload(endpoint, backend)
                self._verify_observations(endpoint, backend, scopes)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                backend.close()

    @staticmethod
    def _run_concurrent_workload(
        endpoint: str,
        backend: NativeSUTBackend,
    ) -> list[SUTScope]:
        scopes: list[SUTScope] = []
        for index in range(STORE_COUNT):
            scope = SUTScope(
                run_id="run-64",
                history_id=f"history-{index}",
                store_id=hashlib.sha256(f"store-{index}".encode()).hexdigest(),
                store_attempt=1,
                method_fingerprint="a" * 64,
                deployment_id="fixture",
            )
            HTTPMemorySUT(endpoint, token="fixture-token").create(scope)
            scopes.append(scope)

        with ThreadPoolExecutor(max_workers=STORE_COUNT) as executor:
            add_futures = [
                executor.submit(
                    HTTPMemorySUT(endpoint, token="fixture-token", timeout_seconds=30).add,
                    AddRequest(
                        scope,
                        f"request-{index}",
                        HistoryEvent(
                            f"event-{index}",
                            str(index),
                            f"session-{index}",
                            "user",
                            f"fixture content {index}",
                        ),
                        "b" * 64,
                    ),
                )
                for index, scope in enumerate(scopes)
            ]
            for future in add_futures:
                future.result(timeout=30)

        for scope in scopes:
            backend.seal(scope.store_id)

        with ThreadPoolExecutor(max_workers=STORE_COUNT) as executor:
            search_futures = [
                executor.submit(
                    HTTPMemorySUT(endpoint, token="fixture-token", timeout_seconds=30).search,
                    SearchRequest(
                        scope.store_id,
                        f"query-{index}",
                        f"retrieval-{index}",
                        "fixture question",
                        1,
                    ),
                )
                for index, scope in enumerate(scopes)
            ]
            for future in search_futures:
                future.result(timeout=30)
        return scopes

    def _verify_observations(
        self,
        endpoint: str,
        backend: NativeSUTBackend,
        scopes: list[SUTScope],
    ) -> None:
        observation_rows = 0
        attribution_errors: list[str] = []
        observed_tokens = 0
        watermark_checks_passed = 0
        add_intervals: list[tuple[int, int]] = []
        for index, scope in enumerate(scopes):
            watermark = backend.journal.watermark(scope.store_id)
            rows = HTTPMemorySUT(endpoint, token="fixture-token").read_observations(
                scope.store_id,
                watermark=watermark,
            )
            observation_rows += len(rows)
            if not rows or rows[-1].sequence != watermark:
                attribution_errors.append(f"watermark:{index}")
            else:
                watermark_checks_passed += 1
            for row in rows:
                scope_ok = (
                    row.store_id == scope.store_id
                    and row.run_id == scope.run_id
                    and row.history_id == scope.history_id
                )
                hint_ok = row.metadata.get("store_hint") in {None, scope.store_id}
                if not scope_ok or not hint_ok:
                    attribution_errors.append(row.observation_id)
                if row.work_kind == "embedding":
                    if row.operation_id != f"request-{index}":
                        attribution_errors.append(row.observation_id)
                    observed_tokens += row.usage["total_tokens"]
                if row.work_kind == "native_retrieval":
                    retrieval_ok = (
                        row.operation_id == f"retrieval-{index}"
                        and row.query_id == f"query-{index}"
                        and row.retrieval_execution_id == f"retrieval-{index}"
                    )
                    if not retrieval_ok:
                        attribution_errors.append(row.observation_id)
                if row.work_kind == "native_operation" and row.operation_id == f"request-{index}":
                    started_at = row.metadata.get("started_monotonic_ns")
                    finished_at = row.metadata.get("finished_monotonic_ns")
                    started_int = isinstance(started_at, int) and not isinstance(started_at, bool)
                    finished_int = isinstance(finished_at, int) and not isinstance(
                        finished_at, bool
                    )
                    if started_int and finished_int and row.state == "succeeded":
                        if finished_at >= started_at:
                            add_intervals.append((started_at, finished_at))
                        else:
                            attribution_errors.append(row.observation_id)
                    else:
                        attribution_errors.append(row.observation_id)

        expected_tokens = sum(len(f"fixture content {index}") for index in range(STORE_COUNT))
        self.assertEqual(_measure_peak_intervals(add_intervals), STORE_COUNT)
        self.assertEqual(ConcurrentFixtureEngine.peak_active_adds, STORE_COUNT)
        self.assertEqual(ConcurrentFixtureEngine.peak_provider_calls, STORE_COUNT)
        self.assertEqual(observation_rows, STORE_COUNT * 6)
        self.assertEqual(attribution_errors, [])
        self.assertEqual(observed_tokens, expected_tokens)
        self.assertEqual(watermark_checks_passed, STORE_COUNT)


if __name__ == "__main__":
    unittest.main()
