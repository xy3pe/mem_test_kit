"""Sequential writes, idempotent retries, and committed-generation Search."""

import logging
import math
import threading
from contextlib import contextmanager
from uuid import uuid4

from anyio import to_thread

from .admission import AdmissionController, request_digest
from .models import AddRequest

logger = logging.getLogger("aml_adapter.service")


class _RebuildGate:
    def __init__(self):
        self.lock = threading.Lock()
        self.references = 0


class MemoryService:
    def __init__(self, backend, ledger, max_concurrency=4, request_type=AddRequest,
                 max_waiting=256):
        self.backend = backend
        self.request_type = request_type
        self.ledger = ledger
        self.admission = AdmissionController(max_concurrency, max_waiting)
        self._rebuild_gates_lock = threading.Lock()
        self._rebuild_gates = {}
        if not backend.persistent:
            ledger.invalidate_all()

    @staticmethod
    def response(request):
        return {"success": True, "request_id": request.request_id,
                "user_id": request.user_id, "session_id": request.session_id}

    @contextmanager
    def _rebuild_gate(self, user_id):
        with self._rebuild_gates_lock:
            gate = self._rebuild_gates.get(user_id)
            if gate is None:
                gate = _RebuildGate()
                self._rebuild_gates[user_id] = gate
            gate.references += 1
        try:
            with gate.lock:
                yield
        finally:
            with self._rebuild_gates_lock:
                gate.references -= 1
                if gate.references == 0 and self._rebuild_gates.get(user_id) is gate:
                    del self._rebuild_gates[user_id]

    def rebuild(self, user_id):
        # 任何失败/崩溃都不能在可能已部分写入的旧 scope 上盲目重放。
        generation = uuid4().hex
        for payload in self.ledger.history(user_id):
            self.backend.add(self.request_type.model_validate(payload), generation)
        self.ledger.finish(user_id, generation)
        return generation

    def _add(self, request, digest):
        generation, dirty, done = self.ledger.prepare(request, digest, uuid4().hex)
        if done:
            logger.info("add_ledger result=replay_hit")
            return self.response(request)
        if dirty:
            self.rebuild(request.user_id)
        else:
            self.backend.add(request, generation)
            self.ledger.finish(request.user_id, generation)
        return self.response(request)

    async def add(self, request):
        digest = request_digest(request)
        if self.ledger.classify(request.user_id, request.request_id, digest) == "replay_hit":
            logger.info("add_ledger result=replay_hit")
            return self.response(request)

        async def run():
            return await to_thread.run_sync(self._add, request, digest)

        return await self.admission.add(request.user_id, request.request_id, digest, run)

    def _search(self, request):
        user = self.ledger.user(request.user_id)
        if user is None:
            return {"data": []}
        if user["dirty"]:
            with self._rebuild_gate(request.user_id):
                user = self.ledger.user(request.user_id)
                if user is None:
                    return {"data": []}
                generation = (self.rebuild(request.user_id) if user["dirty"]
                              else user["generation"])
        else:
            generation = user["generation"]
        items = self.backend.search(request, generation)
        data, seen = [], set()
        for item in items:
            if not isinstance(item.get("id"), str) or not item["id"].strip():
                raise RuntimeError("backend returned invalid memory id")
            if not isinstance(item.get("content"), str) or not item["content"].strip():
                raise RuntimeError("backend returned invalid memory content")
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            record = {"id": item["id"], "content": item["content"]}
            score = item.get("score")
            if isinstance(score, (float, int)) and not isinstance(score, bool) and math.isfinite(score):
                record["score"] = score
            if item.get("created_at"):
                record["created_at"] = item["created_at"]
            for field in ("message_at", "event_at"):
                if field in item:
                    record[field] = item[field]
            data.append(record)
            if len(data) == request.top_k:
                break
        return {"data": data}

    async def search(self, request):
        async def run():
            return await to_thread.run_sync(self._search, request)

        return await self.admission.search(request.user_id, run)
