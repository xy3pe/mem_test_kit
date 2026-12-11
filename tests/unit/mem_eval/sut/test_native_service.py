"""Unit tests for ``NativeSUTBackend`` concurrency, isolation, durability, and lifecycle."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.specs import canonical_sha256
from mem_eval.common.contracts.sut import AddRequest, BuildState, SearchRequest, SUTScope
from mem_eval.sut.observer import snapshot_value
from mem_eval.sut.service_backend import NativeSUTBackend, NativeSUTConfig


class FixtureEngine:
    calls = 0
    instances = 0
    barrier: threading.Barrier | None = None
    gates: dict[str, threading.Event] = {}
    entered: dict[str, threading.Event] = {}
    closed: list[str] = []
    state_lock = threading.Lock()
    swallow_observe_errors = False

    def __init__(
        self,
        directory: Path,
        semantics: Mapping[str, Any],
        provider: Mapping[str, str],
        observe: Callable[..., Any],
    ) -> None:
        del directory, semantics, provider
        with FixtureEngine.state_lock:
            FixtureEngine.instances += 1
        self.observe = observe

    def add(self, store_id: str, request_id: str, event: Mapping[str, Any]) -> list[str]:
        del event
        with FixtureEngine.state_lock:
            FixtureEngine.calls += 1
            entered = FixtureEngine.entered.setdefault(store_id, threading.Event())
            gate = FixtureEngine.gates.get(store_id)
            barrier = FixtureEngine.barrier
        entered.set()
        if barrier is not None:
            barrier.wait(timeout=3)
        if gate is not None and not gate.wait(timeout=3):
            raise TimeoutError("fixture Add gate timed out")
        try:
            self.observe(
                work_kind="embedding",
                state="succeeded",
                duration_ms=1,
                usage_status="observed",
                usage={"prompt_tokens": 7, "completion_tokens": 0, "total_tokens": 7},
                metadata={},
            )
        except Exception:
            if not FixtureEngine.swallow_observe_errors:
                raise
        return [request_id]

    @staticmethod
    def complete(store_id: str) -> dict[str, Any]:
        del store_id
        return {"degraded": False}

    @staticmethod
    def search(store_id: str, question: str, top_n: int) -> dict[str, Any]:
        del store_id, question, top_n
        return {
            "data": [
                {
                    "id": "window",
                    "content": "verbatim",
                    "score": 1,
                    "source_ids": ["r1", "r2"],
                }
            ]
        }

    @staticmethod
    def close() -> None:
        FixtureEngine.closed.append("closed")


class NativeServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.patcher = patch.dict(
            "mem_eval.sut.service_backend.NATIVE_ENGINES",
            {"mnemotree": FixtureEngine},
        )
        self.patcher.start()
        FixtureEngine.calls = 0
        FixtureEngine.instances = 0
        FixtureEngine.barrier = None
        FixtureEngine.gates = {}
        FixtureEngine.entered = {}
        FixtureEngine.closed = []
        FixtureEngine.swallow_observe_errors = False
        self.scope = SUTScope("run", "history", "a" * 64, 1, "b" * 64, "deployment")
        self.backend = self.open_backend()
        self.backend.create(self.scope)

    def tearDown(self) -> None:
        self.backend.close()
        self.patcher.stop()
        self.directory.cleanup()

    def open_backend(self) -> NativeSUTBackend:
        return NativeSUTBackend(
            NativeSUTConfig(
                kind="mnemotree",
                source_root=self.root,
                root=self.root,
                embedding_url="http://fixture",
                embedding_token="local",
                verify=False,
            )
        )

    def request(self, request_id: str = "r1", event_id: str = "e1") -> AddRequest:
        return AddRequest(
            self.scope,
            request_id,
            HistoryEvent(event_id, event_id, "session", "user", "verbatim"),
            "c" * 64,
        )

    def run_threads(self, targets: Sequence[Callable[[], Any]]) -> None:
        errors: list[BaseException] = []

        def run(target: Callable[[], Any]) -> None:
            try:
                target()
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=run, args=(target,), daemon=True) for target in targets]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "worker thread did not finish")
        if errors:
            raise errors[0]

    def test_different_stores_execute_native_adds_concurrently(self) -> None:
        other = replace(self.scope, history_id="history-2", store_id="d" * 64)
        self.backend.create(other)
        FixtureEngine.barrier = threading.Barrier(2)
        self.run_threads(
            (
                lambda: self.backend.add(self.request()),
                lambda: self.backend.add(replace(self.request("r2", "e2"), scope=other)),
            )
        )
        self.assertEqual(self.backend.status(self.scope.store_id).completed_operations, 1)
        self.assertEqual(self.backend.status(other.store_id).completed_operations, 1)

    def test_concurrent_create_reuses_one_engine_per_store(self) -> None:
        scope = replace(self.scope, history_id="history-create", store_id="e" * 64)
        self.run_threads((lambda: self.backend.create(scope), lambda: self.backend.create(scope)))
        self.assertEqual(FixtureEngine.instances, 2)

    def test_same_store_add_waits_for_store_lock_and_preserves_receipt_order(self) -> None:
        gate = threading.Event()
        entered = threading.Event()
        second_attempting = threading.Event()
        FixtureEngine.entered[self.scope.store_id] = entered
        FixtureEngine.gates[self.scope.store_id] = gate
        errors: list[BaseException] = []

        def add(req: AddRequest) -> None:
            try:
                self.backend.add(req)
            except BaseException as error:
                errors.append(error)

        # pylint: disable=protected-access
        original_guard = self.backend._store_guard

        @contextmanager
        def observe_second_attempt(store_id: str) -> Iterator[float]:
            if threading.current_thread().name == "second-add":
                second_attempting.set()
            with original_guard(store_id) as wait_ms:
                yield wait_ms

        first = threading.Thread(
            target=add, args=(self.request("r1", "e1"),), name="first-add", daemon=True
        )
        second = threading.Thread(
            target=add, args=(self.request("r2", "e2"),), name="second-add", daemon=True
        )
        with patch.object(self.backend, "_store_guard", observe_second_attempt):
            first.start()
            self.assertTrue(entered.wait(3))
            second.start()
            self.assertTrue(second_attempting.wait(3))
            self.assertEqual(FixtureEngine.calls, 1)
            gate.set()
            first.join(timeout=5)
            second.join(timeout=5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        receipts = self.backend.journal.receipts(self.scope.store_id)
        self.assertEqual([row["request_id"] for row in receipts], ["r1", "r2"])
        second_span = next(
            row
            for row in self.backend.observations(self.scope.store_id)
            if row.work_kind == "native_operation" and row.operation_id == "r2"
        )
        self.assertGreater(second_span.metadata["store_lock_wait_ms"], 0)

    def test_observation_write_failure_cannot_be_swallowed_by_native_engine(self) -> None:
        original = self.backend.journal.observe
        FixtureEngine.swallow_observe_errors = True

        def fail_provider_observation(store_id: str, row: Mapping[str, Any]) -> int:
            if row["work_kind"] == "embedding":
                raise OSError("journal unavailable")
            return original(store_id, row)

        with (
            patch.object(self.backend.journal, "observe", side_effect=fail_provider_observation),
            self.assertRaisesRegex(RuntimeError, "observation was not persisted"),
        ):
            self.backend.add(self.request())

        span = next(
            row
            for row in self.backend.observations(self.scope.store_id)
            if row.work_kind == "native_operation"
        )
        self.assertEqual(span.state, "failed")
        self.assertTrue(span.metadata["observation_write_failed"])
        self.assertEqual(self.backend.status(self.scope.store_id).build_state, BuildState.FAILED)

    def test_add_does_not_publish_completion_before_observation_commit(self) -> None:
        original = self.backend.journal.observe
        entered = threading.Event()
        release = threading.Event()

        def block_observation(store_id: str, row: Mapping[str, Any]) -> int:
            if row["work_kind"] == "embedding":
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("observation wait timed out")
            return original(store_id, row)

        def add() -> None:
            with patch.object(self.backend.journal, "observe", side_effect=block_observation):
                self.backend.add(self.request())

        worker = threading.Thread(target=add, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(3))
        receipt = self.backend.journal.receipt(self.scope.store_id, "r1")
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["state"], "running")  # type: ignore[index]
        release.set()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        done_receipt = self.backend.journal.receipt(self.scope.store_id, "r1")
        self.assertEqual(done_receipt["state"], "completed")  # type: ignore[index]
        self.assertEqual(
            self.backend.status(self.scope.store_id).observation_watermark,
            self.backend.journal.watermark(self.scope.store_id),
        )

    def test_close_drains_started_work_and_rejects_new_work(self) -> None:
        gate = threading.Event()
        entered = threading.Event()
        FixtureEngine.entered[self.scope.store_id] = entered
        FixtureEngine.gates[self.scope.store_id] = gate
        add_error: list[BaseException] = []

        def add() -> None:
            try:
                self.backend.add(self.request())
            except BaseException as error:
                add_error.append(error)

        worker = threading.Thread(target=add, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(3))
        closer = threading.Thread(target=self.backend.close, daemon=True)
        closer.start()
        deadline = time.monotonic() + 3
        # pylint: disable=protected-access
        while not self.backend._closing and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.backend._closing)
        with self.assertRaisesRegex(RuntimeError, "closing"):
            self.backend.status(self.scope.store_id)
        gate.set()
        worker.join(timeout=5)
        closer.join(timeout=5)
        self.assertFalse(worker.is_alive() or closer.is_alive())
        self.assertEqual(add_error, [])
        self.assertTrue(self.backend.root_lock.closed)

    def test_delete_waits_for_started_add_before_removing_store(self) -> None:
        gate = threading.Event()
        entered = threading.Event()
        FixtureEngine.entered[self.scope.store_id] = entered
        FixtureEngine.gates[self.scope.store_id] = gate
        errors: list[BaseException] = []

        def add() -> None:
            try:
                self.backend.add(self.request())
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=add, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(3))
        remover = threading.Thread(
            target=self.backend.delete,
            args=(self.scope.store_id,),
            daemon=True,
        )
        remover.start()
        gate.set()
        worker.join(timeout=5)
        remover.join(timeout=5)
        self.assertFalse(worker.is_alive() or remover.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(FixtureEngine.closed, ["closed"])
        self.assertFalse((self.root / self.scope.store_id).exists())
        self.assertEqual(self.backend.status(self.scope.store_id).build_state, BuildState.FAILED)
        with self.assertRaisesRegex(ValueError, "does not accept Add"):
            self.backend.add(self.request("r2", "e2"))

    def test_idempotency_and_sources_survive_reopen(self) -> None:
        req = self.request()
        self.backend.add(req)
        self.backend.add(self.request("r2", "e2"))
        self.backend.seal(self.scope.store_id)
        self.backend.close()
        self.backend = self.open_backend()
        self.backend.add(req)
        self.assertEqual(FixtureEngine.calls, 2)
        with self.assertRaisesRegex(ValueError, "different input"):
            self.backend.add(replace(req, history_payload_sha256="d" * 64))
        result = self.backend.search(
            SearchRequest(self.scope.store_id, "q1", "search", "question", 100)
        )
        self.assertEqual(result.items[0].source_event_ids, ("e1", "e2"))
        self.assertEqual(result.items[0].content, "verbatim")
        embedding_rows = [
            row
            for row in self.backend.observations(self.scope.store_id)
            if row.work_kind == "embedding"
        ]
        self.assertEqual(sum(row.usage["total_tokens"] for row in embedding_rows), 14)

    def test_running_receipt_cannot_be_retried_or_sealed_as_success(self) -> None:
        req = self.request()
        event = snapshot_value(req.event)
        fingerprint = canonical_sha256({"event": event, "history": req.history_payload_sha256})
        self.backend.journal.begin(self.scope.store_id, "r1", fingerprint, event)
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.backend.add(req)
        self.assertEqual(self.backend.seal(self.scope.store_id).build_state, BuildState.UNCERTAIN)
        self.assertEqual(FixtureEngine.calls, 0)

    def test_store_root_has_only_one_service_owner(self) -> None:
        with self.assertRaisesRegex(ValueError, "owns this store root"):
            self.open_backend()

    def test_starwing_cannot_silently_disable_sparse(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires dense\\+sparse"):
            NativeSUTBackend(
                NativeSUTConfig(
                    kind="starwing",
                    source_root=self.root,
                    root=self.root / "starwing",
                    embedding_url="http://fixture",
                    embedding_token="local",
                    verify=False,
                )
            )
        self.assertFalse((self.root / "starwing").exists())

    def test_failed_native_add_and_degraded_completion_remain_explicit(self) -> None:
        with (
            patch.object(FixtureEngine, "add", side_effect=RuntimeError("provider unavailable")),
            self.assertRaises(RuntimeError),
        ):
            self.backend.add(self.request())
        self.assertEqual(self.backend.status(self.scope.store_id).build_state, BuildState.FAILED)
        self.assertTrue(
            any(row.state == "failed" for row in self.backend.observations(self.scope.store_id))
        )
        other = replace(self.scope, store_id="d" * 64)
        self.backend.create(other)
        self.backend.add(replace(self.request(), scope=other))
        with patch.object(
            FixtureEngine,
            "complete",
            return_value={"degraded": True, "missing_vectors": 1},
        ):
            status = self.backend.seal(other.store_id)
        self.assertEqual(status.build_state, BuildState.DEGRADED)
        self.assertTrue(status.observation_complete)


if __name__ == "__main__":
    unittest.main()
