"""Durable MemorySUT lifecycle around fixed native engines."""

from __future__ import annotations

import json
import fcntl
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..contracts.specs import canonical_sha256
from ..contracts.native_suts import COMMITS, REPOSITORIES, native_semantics
from ..contracts.sut import AddRequest, BuildState, EvidenceItem, IngestReceipt, ProvenanceStatus, SUTScope, SearchRequest, SearchResult, StoreStatus
from ..contracts.sut_observation import SUTObservation
from ..storage.sut_journal import SUTJournal
from .observer import snapshot_value
from .third_party import NATIVE_ENGINES, verify_source


@dataclass
class _NativeOperationContext:
    scope: SUTScope
    operation_id: str
    phase: str
    query_id: str | None
    store_lock_wait_ms: float
    started_monotonic_ns: int
    observation_failed: threading.Event = field(default_factory=threading.Event)


class NativeSUTBackend:
    def __init__(self, *, kind: str, source_root: Path, root: Path, embedding_url: str,
                 embedding_token: str, verify: bool = True) -> None:
        if kind not in NATIVE_ENGINES:
            raise ValueError("unsupported native SUT")
        if kind == "starwing":
            raise ValueError("starwingMem requires dense+sparse embeddings; the current BGE gateway supplies dense only; awaiting sparse provider decision")
        if verify:
            verify_source(kind, source_root.resolve())
        self.kind = kind
        self.semantics = native_semantics(kind)
        self.identity = {
            "kind": kind, "repository": REPOSITORIES[kind], "commit": COMMITS[kind],
            "adapter_contract": "mem2-sut-v1", "semantic_config_sha256": canonical_sha256(self.semantics),
        }
        self.journal = SUTJournal(root)
        self.root_lock = (self.journal.root / ".service.lock").open("a")
        try:
            fcntl.flock(self.root_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.root_lock.close()
            raise ValueError("another native SUT service owns this store root") from None
        self.provider = {"base_url": embedding_url, "token": embedding_token}
        self.engines: dict = {}
        self._registry_lock = threading.Lock()
        self._store_locks: dict[str, threading.RLock] = {}
        self._shutdown_lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._service_instance_id = uuid.uuid4().hex
        self._operation_context: ContextVar[_NativeOperationContext | None] = ContextVar(
            f"native-sut-operation-{id(self)}", default=None
        )

    def describe(self) -> dict:
        return {"spec": self.identity, "semantics": self.semantics}

    @contextmanager
    def _store_guard(self, store_id: str):
        with self._registry_lock:
            if self._closing:
                raise RuntimeError("native SUT service is closing")
            store_lock = self._store_locks.setdefault(store_id, threading.RLock())
        started = time.perf_counter()
        store_lock.acquire()
        wait_ms = (time.perf_counter() - started) * 1000
        try:
            with self._registry_lock:
                if self._closing:
                    raise RuntimeError("native SUT service is closing")
            yield wait_ms
        finally:
            store_lock.release()

    def _engine(self, store_id: str):
        row = self.journal.store(store_id)
        if row["state"] == "deleted":
            raise ValueError("store has been deleted")
        if json.loads(row["identity"]) != self.identity:
            raise ValueError("store was created with another native identity")
        with self._registry_lock:
            engine = self.engines.get(store_id)
        if engine is not None:
            return engine
        directory = self.journal.root / store_id
        directory.mkdir(exist_ok=True)
        engine = NATIVE_ENGINES[self.kind](directory, self.semantics, self.provider, self._observe)
        with self._registry_lock:
            self.engines[store_id] = engine
        return engine

    @contextmanager
    def _operation(
        self,
        store_id: str,
        operation_id: str,
        phase: str,
        query_id: str | None = None,
        *,
        store_lock_wait_ms: float = 0.0,
    ):
        if self._operation_context.get() is not None:
            raise RuntimeError("native operation context is already active")
        scope = SUTScope(**json.loads(self.journal.store(store_id)["scope"]))
        started = time.perf_counter()
        context = _NativeOperationContext(
            scope=scope,
            operation_id=operation_id,
            phase=phase,
            query_id=query_id,
            store_lock_wait_ms=store_lock_wait_ms,
            started_monotonic_ns=time.monotonic_ns(),
        )
        token = self._operation_context.set(context)
        state = "succeeded"
        error: BaseException | None = None
        error_traceback = None
        try:
            yield
        except BaseException as caught:
            state = "failed"
            error = caught
            error_traceback = caught.__traceback__
        finally:
            finished_monotonic_ns = time.monotonic_ns()
            if context.observation_failed.is_set():
                state = "failed"
                if error is None:
                    error = RuntimeError("native operation observation was not persisted")
                    error_traceback = None
            try:
                self._observe(
                    work_kind="native_operation",
                    state=state,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    usage_status="not_applicable",
                    usage={},
                    metadata={
                        "span_only": True,
                        "service_instance_id": self._service_instance_id,
                        "store_lock_wait_ms": context.store_lock_wait_ms,
                        "started_monotonic_ns": context.started_monotonic_ns,
                        "finished_monotonic_ns": finished_monotonic_ns,
                        "observation_write_failed": context.observation_failed.is_set(),
                    },
                )
            except BaseException as caught:
                if error is None:
                    error = caught
                    error_traceback = caught.__traceback__
            finally:
                self._operation_context.reset(token)
        if error is not None:
            raise error.with_traceback(error_traceback)

    def _observe(self, *, work_kind, state, duration_ms, usage_status, usage, metadata):
        context = self._operation_context.get()
        if context is None:
            raise RuntimeError("model call outside an attributed native operation")
        scope = context.scope
        row = {
            "observation_id": uuid.uuid4().hex, "sequence": 0,
            "observed_at": datetime.now(timezone.utc).isoformat(), "run_id": scope.run_id,
            "sut_kind": self.kind, "history_id": scope.history_id, "store_id": scope.store_id,
            "store_attempt": scope.store_attempt, "stage_execution_id": context.operation_id,
            "operation_id": context.operation_id, "task_id": context.operation_id, "parent_task_id": None,
            "span_id": uuid.uuid4().hex, "parent_span_id": context.operation_id,
            "query_id": context.query_id,
            "retrieval_execution_id": context.operation_id if context.phase == "retrieval" else None,
            "trigger_phase": context.phase, "work_kind": work_kind, "state": state,
            "duration_ms": duration_ms, "clock_domain": "service-perf-counter",
            "usage_status": usage_status, "usage": dict(usage), "metadata": dict(metadata),
        }
        try:
            self.journal.observe(scope.store_id, row)
        except BaseException:
            context.observation_failed.set()
            raise

    def create(self, scope: SUTScope) -> StoreStatus:
        with self._store_guard(scope.store_id):
            self.journal.create(scope.store_id, snapshot_value(scope), self.identity)
            self._engine(scope.store_id)
            return self._status(scope.store_id)

    def add(self, request: AddRequest) -> IngestReceipt:
        with self._store_guard(request.scope.store_id) as store_lock_wait_ms:
            scope = request.scope
            row = self.journal.store(scope.store_id)
            if json.loads(row["scope"]) != snapshot_value(scope):
                raise ValueError("Add scope differs from created store")
            event = snapshot_value(request.event)
            fingerprint = canonical_sha256({"event": event, "history": request.history_payload_sha256})
            existing = self.journal.receipt(scope.store_id, request.request_id)
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise ValueError("Add request_id was reused with different input")
                if existing["state"] != "completed":
                    raise RuntimeError("previous Add is failed or uncertain; refusing automatic resubmission")
                native_ids = json.loads(existing["native_ids"])
            else:
                if row["closed"] or row["state"] in {"failed", "deleted"}:
                    raise ValueError("store does not accept Add")
                self.journal.begin(scope.store_id, request.request_id, fingerprint, event)
                self.journal.state(scope.store_id, "running")
                try:
                    with self._operation(
                        scope.store_id,
                        request.request_id,
                        "build",
                        store_lock_wait_ms=store_lock_wait_ms,
                    ):
                        native_ids = self._engine(scope.store_id).add(scope.store_id, request.request_id, event)
                    self.journal.finish(scope.store_id, request.request_id, "completed", native_ids, event)
                except BaseException:
                    self.journal.finish(scope.store_id, request.request_id, "failed", [], event)
                    self.journal.state(scope.store_id, "failed")
                    raise
            return IngestReceipt(request.request_id, request.event.event_id, request.history_payload_sha256, True, request.request_id, "completed", tuple(native_ids))

    def seal(self, store_id: str) -> StoreStatus:
        with self._store_guard(store_id) as store_lock_wait_ms:
            row = self.journal.store(store_id)
            if row["closed"] and row["state"] in {"completed", "degraded"}:
                return self._status(store_id)
            if any(r["state"] != "completed" for r in self.journal.receipts(store_id)):
                self.journal.state(store_id, "failed", close=True)
                return self._status(store_id)
            self.journal.state(store_id, "running", close=True)
            try:
                with self._operation(
                    store_id,
                    f"seal:{store_id}",
                    "build",
                    store_lock_wait_ms=store_lock_wait_ms,
                ):
                    completion = self._engine(store_id).complete(store_id)
                    self._observe(work_kind="completion_barrier", state="completed", duration_ms=None,
                                  usage_status="not_applicable", usage={}, metadata=completion)
                self.journal.state(store_id, "degraded" if completion["degraded"] else "completed", close=True)
            except BaseException:
                self.journal.state(store_id, "failed", close=True)
                raise
            return self._status(store_id)

    def status(self, store_id: str) -> StoreStatus:
        with self._store_guard(store_id):
            return self._status(store_id)

    def _status(self, store_id: str) -> StoreStatus:
        row = self.journal.store(store_id)
        receipts = self.journal.receipts(store_id)
        uncertain = sum(r["state"] == "running" for r in receipts)
        failed = sum(r["state"] == "failed" for r in receipts)
        state = BuildState.UNCERTAIN if uncertain else BuildState(row["state"]) if row["state"] != "deleted" else BuildState.FAILED
        return StoreStatus(
            store_id, bool(row["closed"]), len(receipts), sum(r["state"] == "completed" for r in receipts),
            0, 0, failed + uncertain, state,
            "native-eager-operations-and-explicit-lazy-index-barrier", state is BuildState.DEGRADED,
            not uncertain and state in {BuildState.COMPLETED, BuildState.DEGRADED}, self.journal.watermark(store_id),
            canonical_sha256({"identity": self.identity, "scope": json.loads(row["scope"]), "receipts": receipts}) if row["closed"] else None,
        )

    def search(self, request: SearchRequest) -> SearchResult:
        with self._store_guard(request.store_id) as store_lock_wait_ms:
            status = self._status(request.store_id)
            if not status.terminal or status.build_state is BuildState.FAILED:
                raise ValueError("Search requires a sealed completed or degraded store")
            started = time.perf_counter()
            before = self.journal.watermark(request.store_id)
            with self._operation(
                request.store_id,
                request.retrieval_execution_id,
                "retrieval",
                request.query_id,
                store_lock_wait_ms=store_lock_wait_ms,
            ):
                native = self._engine(request.store_id).search(request.store_id, request.question, request.top_n)
            wall = (time.perf_counter() - started) * 1000
            rows = native["data"]
            if self.kind == "resurface":
                attempts = self.journal.observations(request.store_id, before, 10000)
                logical = {}
                for row in attempts:
                    if row["work_kind"] == "embedding":
                        logical[row["metadata"].get("logical_request_id", row["observation_id"])] = row["state"]
                if any(value == "failed" for value in logical.values()):
                    native["degraded"] = True
                    native["degraded_reason"] = "native_dense_provider_path_failed"
            if len(rows) > request.top_n:
                raise ValueError("native Search returned more than requested TopN")
            sources = self.journal.sources(request.store_id)
            items = []
            for row in rows:
                ids = row.get("source_ids", [])
                supported = bool(ids) and all(value in sources for value in ids)
                events = tuple(dict.fromkeys(sources[value][0] for value in ids if value in sources))
                sessions = tuple(dict.fromkeys(sources[value][1] for value in ids if value in sources))
                items.append(EvidenceItem(str(row["id"]), row["content"], row.get("score"), events if supported else (), sessions if supported else (), ProvenanceStatus.SUPPORTED if supported else ProvenanceStatus.UNAVAILABLE))
            return SearchResult(
                request.top_n, len(items), len(rows), tuple(items),
                "native_candidate_or_packing_shortfall" if len(items) < request.top_n else None,
                bool(native.get("degraded", False)), wall, self.journal.watermark(request.store_id),
                self.journal.watermark(request.store_id), native,
            )

    def observations(self, store_id: str, *, after_sequence: int = 0, limit: int = 1000):
        self.journal.store(store_id)
        return tuple(SUTObservation(**row) for row in self.journal.observations(store_id, after_sequence, limit))

    def delete(self, store_id: str) -> None:
        with self._store_guard(store_id):
            self.journal.store(store_id)
            with self._registry_lock:
                engine = self.engines.get(store_id)
            if engine is not None:
                engine.close()
                with self._registry_lock:
                    self.engines.pop(store_id, None)
            directory = self.journal.root / store_id
            if directory.is_dir():
                shutil.rmtree(directory)
            self.journal.delete(store_id)

    def close(self) -> None:
        with self._shutdown_lock:
            with self._registry_lock:
                if self._closed:
                    return
                self._closing = True
                stores = tuple(self._store_locks.items())
            first_error = None
            for store_id, store_lock in stores:
                with store_lock:
                    with self._registry_lock:
                        engine = self.engines.get(store_id)
                    if engine is not None:
                        try:
                            engine.close()
                        except BaseException as caught:
                            if first_error is None:
                                first_error = caught
                        else:
                            with self._registry_lock:
                                self.engines.pop(store_id, None)
            if first_error is not None:
                raise first_error
            with self._registry_lock:
                self._closed = True
                self.engines.clear()
                self._store_locks.clear()
            if not self.root_lock.closed:
                fcntl.flock(self.root_lock.fileno(), fcntl.LOCK_UN)
                self.root_lock.close()


__all__ = ["NativeSUTBackend", "native_semantics"]
