"""Shared test-session guardrails and offline in-memory fake fixtures for mem_test_kit.

Provides CPython 3.11/3.12 ``ast.parse`` thread-safety serialization (gh-106905,
aligned with agent-memory) and zero-network In-Memory Fake implementations of
``mem_eval.common.ports`` so architecture and unit tests run deterministically offline.
"""

from __future__ import annotations

import ast
import functools
import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from importlib.util import find_spec
from typing import Any

import pytest

from mem_eval.common.hashing import sha256_bytes
from mem_eval.common.ports import GatewayResponse

_AST_RACE_MESSAGE = "AST constructor recursion depth mismatch"
_AST_PARSE_ATTEMPTS = 4
_AST_PARSE_LOCK = threading.RLock()


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Keep optional SDK tests collectable even in a minimal offline environment."""
    if item.get_closest_marker("jiuwen") and find_spec("jiuwen_memory") is None:
        pytest.skip(
            "Missing jiuwen_memory SDK. Covered by the Agent Memory compatibility job in CI."
        )


class InMemoryRunStore:
    """In-memory implementation of ``RunStorePort`` for deterministic offline tests."""

    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}

    def upsert_job(self, job_id: str, payload: Mapping[str, Any]) -> None:
        self._jobs[job_id] = dict(payload)

    def get_job(self, job_id: str) -> Mapping[str, Any] | None:
        item = self._jobs.get(job_id)
        return dict(item) if item is not None else None

    def list_jobs(self, *, status: str | None = None) -> Sequence[Mapping[str, Any]]:
        if status is None:
            return [dict(v) for v in self._jobs.values()]
        return [dict(v) for v in self._jobs.values() if v.get("status") == status]


class InMemoryArtifactStore:
    """In-memory implementation of ``ArtifactStorePort``."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    def write_artifact(self, key: str, data: bytes) -> str:
        self._blobs[key] = data
        return sha256_bytes(data)

    def read_artifact(self, key: str) -> bytes:
        if key not in self._blobs:
            raise KeyError(f"artifact not found: {key}")
        return self._blobs[key]


class FakeGatewayClient:
    """Deterministic in-memory ``GatewayClient`` recording all outgoing calls."""

    def __init__(
        self,
        responder: Callable[[str, Mapping[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, Any], float]] = []
        self._responder = responder

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> GatewayResponse:
        self.calls.append((url, dict(headers), dict(payload), timeout))
        body_doc = self._responder(url, payload) if self._responder else {"ok": True}
        return GatewayResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps(body_doc, ensure_ascii=False).encode("utf-8"),
        )


class FakeSUTAdapter:
    """Deterministic in-memory ``SUTAdapter`` storing ingested messages per scope."""

    def __init__(self) -> None:
        self.memories: dict[str, list[dict[str, Any]]] = {}

    def add_messages(
        self,
        *,
        scope_id: str,
        messages: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any]:
        bucket = self.memories.setdefault(scope_id, [])
        bucket.extend(dict(msg) for msg in messages)
        return {"added": len(messages), "total": len(bucket)}

    def search(
        self,
        *,
        scope_id: str,
        query: str,
        top_k: int,
    ) -> Sequence[Mapping[str, Any]]:
        terms = [tok for tok in query.lower().split() if tok]
        items = self.memories.get(scope_id, [])
        matched = [
            item
            for item in items
            if not terms or any(tok in str(item.get("content", "")).lower() for tok in terms)
        ]
        return matched[:top_k]


def _guard_ast_parse(parse: Callable[..., Any]) -> Callable[..., Any]:
    """Serialize ``ast.parse`` calls to avoid CPython 3.11/3.12 gh-106905 races."""

    @functools.wraps(parse)
    def guarded(source: Any, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(_AST_PARSE_ATTEMPTS):
            try:
                with _AST_PARSE_LOCK:
                    return parse(source, *args, **kwargs)
            except SystemError as exc:
                if _AST_RACE_MESSAGE not in str(exc) or attempt == _AST_PARSE_ATTEMPTS - 1:
                    raise
                time.sleep(0.01 * (attempt + 1))
        raise RuntimeError("unreachable")  # pragma: no cover

    return guarded


@pytest.fixture(scope="session", autouse=True)
def _serialize_source_parsing() -> Iterator[None]:
    """Install thread-safe ``ast.parse`` wrapper for the test session."""
    original = ast.parse
    ast.parse = _guard_ast_parse(original)
    try:
        yield
    finally:
        ast.parse = original


@pytest.fixture
def in_memory_run_store() -> InMemoryRunStore:
    return InMemoryRunStore()


@pytest.fixture
def in_memory_artifact_store() -> InMemoryArtifactStore:
    return InMemoryArtifactStore()


@pytest.fixture
def fake_gateway_client() -> FakeGatewayClient:
    return FakeGatewayClient()


@pytest.fixture
def fake_sut_adapter() -> FakeSUTAdapter:
    return FakeSUTAdapter()
