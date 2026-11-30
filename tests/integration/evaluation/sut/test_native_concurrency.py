import asyncio
import hashlib
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from template.evaluation.contracts.benchmark import HistoryEvent
from template.evaluation.contracts.sut import AddRequest, SUTScope, SearchRequest
from template.evaluation.sut.http_client import HTTPMemorySUT
from template.evaluation.sut.http_service import make_server
from template.evaluation.sut.service_backend import NativeSUTBackend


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

    def __init__(self, directory, semantics, provider, observe):
        self.observe = observe
        self.requests = {}
        self.state_lock = threading.Lock()

    @classmethod
    def reset(cls):
        cls.add_barrier = threading.Barrier(STORE_COUNT)
        cls.search_barrier = threading.Barrier(STORE_COUNT)
        cls.provider_barrier = threading.Barrier(STORE_COUNT)
        cls.active_adds = 0
        cls.peak_active_adds = 0
        cls.active_provider_calls = 0
        cls.peak_provider_calls = 0

    @classmethod
    def enter_add(cls):
        with cls.stats_lock:
            cls.active_adds += 1
            cls.peak_active_adds = max(cls.peak_active_adds, cls.active_adds)

    @classmethod
    def leave_add(cls):
        with cls.stats_lock:
            cls.active_adds -= 1

    @classmethod
    def enter_provider(cls):
        with cls.stats_lock:
            cls.active_provider_calls += 1
            cls.peak_provider_calls = max(cls.peak_provider_calls, cls.active_provider_calls)

    @classmethod
    def leave_provider(cls):
        with cls.stats_lock:
            cls.active_provider_calls -= 1

    async def _observe_from_thread(self, *, work_kind, tokens, store_id):
        await asyncio.to_thread(
            self._provider_attempt,
            work_kind=work_kind,
            tokens=tokens,
            store_id=store_id,
        )

    def _provider_attempt(self, *, work_kind, tokens, store_id):
        type(self).enter_provider()
        try:
            type(self).provider_barrier.wait(timeout=10)
            self.observe(
                work_kind=work_kind,
                state="succeeded",
                duration_ms=1.0,
                usage_status="observed",
                usage={
                    "prompt_tokens": tokens,
                    "completion_tokens": 0,
                    "total_tokens": tokens,
                },
                metadata={"store_hint": store_id},
            )
        finally:
            type(self).leave_provider()

    def add(self, store_id, request_id, event):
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

    def complete(self, store_id):
        return {"degraded": False, "completion_semantics": "fixture_atomic_add"}

    def search(self, store_id, question, top_n):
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
            "data": [{
                "id": request_id,
                "content": "fixture result",
                "score": 1.0,
                "source_ids": [request_id],
            }]
        }

    def close(self):
        return None


class NativeConcurrencyTests(unittest.TestCase):
    def test_64_stores_execute_through_http_with_exact_observation_attribution(self):
        ConcurrentFixtureEngine.reset()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.dict(
                "template.evaluation.sut.service_backend.NATIVE_ENGINES",
                {"mnemotree": ConcurrentFixtureEngine},
            ):
                backend = NativeSUTBackend(
                    kind="mnemotree",
                    source_root=root,
                    root=root,
                    embedding_url="http://fixture",
                    embedding_token="local",
                    verify=False,
                )
                server = make_server(backend, token="fixture-token")
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                endpoint = f"http://127.0.0.1:{server.server_port}"
                scopes = []
                try:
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

                    started = time.perf_counter()
                    with ThreadPoolExecutor(max_workers=STORE_COUNT) as executor:
                        futures = [
                            executor.submit(
                                HTTPMemorySUT(
                                    endpoint,
                                    token="fixture-token",
                                    timeout_seconds=30,
                                ).add,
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
                        for future in futures:
                            future.result(timeout=30)

                    for scope in scopes:
                        backend.seal(scope.store_id)

                    with ThreadPoolExecutor(max_workers=STORE_COUNT) as executor:
                        futures = [
                            executor.submit(
                                HTTPMemorySUT(
                                    endpoint,
                                    token="fixture-token",
                                    timeout_seconds=30,
                                ).search,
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
                        for future in futures:
                            future.result(timeout=30)
                    elapsed_seconds = time.perf_counter() - started

                    observation_rows = 0
                    attribution_errors = []
                    observed_tokens = 0
                    watermark_checks_passed = 0
                    add_intervals = []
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
                            if (
                                row.store_id != scope.store_id
                                or row.run_id != scope.run_id
                                or row.history_id != scope.history_id
                                or row.metadata.get("store_hint") not in {None, scope.store_id}
                            ):
                                attribution_errors.append(row.observation_id)
                            if row.work_kind == "embedding":
                                if row.operation_id != f"request-{index}":
                                    attribution_errors.append(row.observation_id)
                                observed_tokens += row.usage["total_tokens"]
                            if row.work_kind == "native_retrieval":
                                if (
                                    row.operation_id != f"retrieval-{index}"
                                    or row.query_id != f"query-{index}"
                                    or row.retrieval_execution_id != f"retrieval-{index}"
                                ):
                                    attribution_errors.append(row.observation_id)
                            if (
                                row.work_kind == "native_operation"
                                and row.operation_id == f"request-{index}"
                            ):
                                started_at = row.metadata.get("started_monotonic_ns")
                                finished_at = row.metadata.get("finished_monotonic_ns")
                                if (
                                    type(started_at) is not int
                                    or type(finished_at) is not int
                                    or finished_at < started_at
                                    or type(row.metadata.get("store_lock_wait_ms")) not in {int, float}
                                    or not row.metadata.get("service_instance_id")
                                    or row.state != "succeeded"
                                ):
                                    attribution_errors.append(row.observation_id)
                                else:
                                    add_intervals.append((started_at, finished_at))

                    expected_tokens = sum(
                        len(f"fixture content {index}") for index in range(STORE_COUNT)
                    )
                    events = sorted(
                        [(started, 1) for started, _ in add_intervals]
                        + [(finished, -1) for _, finished in add_intervals],
                        key=lambda item: (item[0], item[1]),
                    )
                    active = 0
                    measured_peak_active_operations = 0
                    for _, delta in events:
                        active += delta
                        measured_peak_active_operations = max(
                            measured_peak_active_operations,
                            active,
                        )
                    probe = {
                        "stores": STORE_COUNT,
                        "peak_active_operations": measured_peak_active_operations,
                        "peak_provider_inflight": ConcurrentFixtureEngine.peak_provider_calls,
                        "observation_rows": observation_rows,
                        "attribution_errors": len(attribution_errors),
                        "expected_tokens": expected_tokens,
                        "observed_tokens": observed_tokens,
                        "watermark_checks_passed": watermark_checks_passed,
                        "elapsed_seconds": round(elapsed_seconds, 3),
                    }
                    print(json.dumps(probe, sort_keys=True))
                    self.assertEqual(
                        measured_peak_active_operations,
                        STORE_COUNT,
                    )
                    self.assertEqual(ConcurrentFixtureEngine.peak_active_adds, STORE_COUNT)
                    self.assertEqual(
                        ConcurrentFixtureEngine.peak_provider_calls,
                        STORE_COUNT,
                    )
                    self.assertEqual(observation_rows, STORE_COUNT * 6)
                    self.assertEqual(attribution_errors, [])
                    self.assertEqual(observed_tokens, expected_tokens)
                    self.assertEqual(watermark_checks_passed, STORE_COUNT)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)
                    backend.close()


if __name__ == "__main__":
    unittest.main()
