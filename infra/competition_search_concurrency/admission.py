"""Async request admission with fair per-user Search readers and Add writers."""

import asyncio
import hashlib
import json
import logging
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .state import ServiceError

logger = logging.getLogger("aml_adapter.admission")


def request_digest(request) -> str:
    canonical = json.dumps(request.model_dump(), sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _identity_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


@dataclass
class _Waiter:
    write: bool
    future: asyncio.Future = field(default_factory=asyncio.Future)
    granted: bool = False


@dataclass
class _UserGate:
    readers: int = 0
    writer: bool = False
    waiters: deque = field(default_factory=deque)
    references: int = 0

    def _dispatch_locked(self) -> None:
        if self.writer:
            return
        while self.waiters and self.waiters[0].future.cancelled():
            self.waiters.popleft()
        if not self.waiters:
            return

        if self.waiters[0].write:
            if self.readers == 0:
                waiter = self.waiters.popleft()
                self.writer = True
                waiter.granted = True
                if not waiter.future.done():
                    waiter.future.set_result(None)
            return

        while self.waiters and not self.waiters[0].write:
            waiter = self.waiters.popleft()
            self.readers += 1
            waiter.granted = True
            if not waiter.future.done():
                waiter.future.set_result(None)

    async def acquire(self, *, write: bool) -> None:
        if not self.writer and not self.waiters:
            if write and self.readers != 0:
                pass
            elif write:
                self.writer = True
                return
            else:
                self.readers += 1
                return

        waiter = _Waiter(write=write)
        self.waiters.append(waiter)
        self._dispatch_locked()
        try:
            await waiter.future
        except BaseException:
            if waiter.granted:
                self._release_locked(write)
            else:
                try:
                    self.waiters.remove(waiter)
                except ValueError:
                    pass
                self._dispatch_locked()
            raise

    def _release_locked(self, write: bool) -> None:
        if write:
            self.writer = False
        else:
            if self.readers <= 0:
                raise RuntimeError("user reader release without acquire")
            self.readers -= 1
        self._dispatch_locked()

    def release(self, *, write: bool) -> None:
        self._release_locked(write)


@dataclass
class _Flight:
    digest: str
    task: asyncio.Task


class AdmissionController:
    """Single-process admission for the competition API."""

    def __init__(self, max_concurrency: int, max_waiting: int):
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        if max_waiting < 0:
            raise ValueError("max_waiting must not be negative")
        self._running = asyncio.Semaphore(max_concurrency)
        self._capacity_lock = asyncio.Lock()
        self._pending = 0
        self._max_pending = max_concurrency + max_waiting
        self._user_gates_lock = asyncio.Lock()
        self._user_gates = {}
        self._flights_lock = asyncio.Lock()
        self._flights = {}

    @asynccontextmanager
    async def _capacity(self):
        async with self._capacity_lock:
            if self._pending >= self._max_pending:
                raise ServiceError(429, "capacity_exceeded")
            self._pending += 1
        try:
            yield
        finally:
            async with self._capacity_lock:
                self._pending -= 1

    @asynccontextmanager
    async def _running_slot(self):
        await self._running.acquire()
        try:
            yield
        finally:
            self._running.release()

    async def _retain_user_gate(self, user_id: str) -> _UserGate:
        async with self._user_gates_lock:
            gate = self._user_gates.get(user_id)
            if gate is None:
                gate = _UserGate()
                self._user_gates[user_id] = gate
            gate.references += 1
            return gate

    async def _release_user_gate(self, user_id: str, gate: _UserGate) -> None:
        async with self._user_gates_lock:
            gate.references -= 1
            if gate.references == 0 and self._user_gates.get(user_id) is gate:
                del self._user_gates[user_id]

    @asynccontextmanager
    async def _user_gate(self, user_id: str, *, write: bool):
        gate = await self._retain_user_gate(user_id)
        acquired = False
        try:
            await gate.acquire(write=write)
            acquired = True
            yield
        finally:
            if acquired:
                gate.release(write=write)
            await self._release_user_gate(user_id, gate)

    @staticmethod
    def _consume_task_exception(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    async def _run_add(self, key, digest: str, runner: Callable[[], Awaitable[dict]]):
        try:
            async with self._capacity():
                async with self._user_gate(key[0], write=True):
                    async with self._running_slot():
                        return await runner()
        finally:
            async with self._flights_lock:
                flight = self._flights.get(key)
                if flight is not None and flight.digest == digest:
                    del self._flights[key]

    async def add(self, user_id: str, request_id: str, digest: str,
                  runner: Callable[[], Awaitable[dict]]) -> dict:
        key = (user_id, request_id)
        started = time.perf_counter()
        async with self._flights_lock:
            flight = self._flights.get(key)
            if flight is not None:
                if flight.digest != digest:
                    logger.info(
                        "add_admission result=request_id_payload_conflict mode=conflict "
                        "user=%s request=%s duration_ms=%.3f",
                        _identity_hash(user_id), _identity_hash(request_id),
                        (time.perf_counter() - started) * 1000,
                    )
                    raise ServiceError(409, "request_id_payload_conflict")
                task = flight.task
                mode = "replay_wait"
            else:
                task = asyncio.create_task(self._run_add(key, digest, runner))
                task.add_done_callback(self._consume_task_exception)
                self._flights[key] = _Flight(digest, task)
                mode = "leader"
        try:
            result = await asyncio.shield(task)
        except ServiceError as exc:
            logger.info(
                "add_admission result=%s mode=%s user=%s request=%s duration_ms=%.3f",
                exc.code, mode, _identity_hash(user_id), _identity_hash(request_id),
                (time.perf_counter() - started) * 1000,
            )
            raise
        except Exception:
            logger.info(
                "add_admission result=backend_error mode=%s user=%s request=%s "
                "duration_ms=%.3f",
                mode, _identity_hash(user_id), _identity_hash(request_id),
                (time.perf_counter() - started) * 1000,
            )
            raise
        logger.info(
            "add_admission result=ok mode=%s user=%s request=%s duration_ms=%.3f",
            mode, _identity_hash(user_id), _identity_hash(request_id),
            (time.perf_counter() - started) * 1000,
        )
        return result

    async def search(self, user_id: str, runner: Callable[[], Awaitable[dict]]) -> dict:
        async with self._capacity():
            async with self._user_gate(user_id, write=False):
                async with self._running_slot():
                    return await runner()
