#!/usr/bin/env python3
"""Deterministic LLM, Embedding and Rerank upstream for the Phase 20 E2E stack."""

from __future__ import annotations

import hashlib
import html
import json
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator

MODEL_DIMENSION = 1024
_UNIT_ID_RE = re.compile(
    r"(?m)^\[unit_id=([0-9a-f-]{36})\]\r?\n"
    r"(?:\[[^\r\n]+\]\r?\n)*"
    r"([^\r\n]+)"
)
_CURRENT_QUERY_RE = re.compile(
    r"<current_query>\r?\n(.*?)\r?\n</current_query>", re.DOTALL
)
_TOKEN_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)


class _State:
    def __init__(self) -> None:
        self.condition = threading.Condition(threading.RLock())
        self.release_generation = 0
        self.hold_pending = {"llm": 0, "embedding": 0, "rerank": 0}
        self.held = Counter()
        self.active = Counter()
        self.max_active = Counter()
        self.requests = Counter()
        self.failures = Counter()
        self.delay = {"llm": 0.0, "embedding": 0.0, "rerank": 0.0}
        self.chat_categories = Counter()
        self.models = Counter()
        self.query_rewrites = 0
        self.query_rewrite_failures = 0
        self.rewrite_failures_remaining = 0
        self.rewritten_queries: list[str] = []
        self.embedding_inputs: list[str] = []

    def reset(self) -> None:
        with self.condition:
            self.release_generation += 1
            self.hold_pending = {"llm": 0, "embedding": 0, "rerank": 0}
            self.held.clear()
            self.active.clear()
            self.max_active.clear()
            self.requests.clear()
            self.failures.clear()
            self.delay = {"llm": 0.0, "embedding": 0.0, "rerank": 0.0}
            self.chat_categories.clear()
            self.models.clear()
            self.query_rewrites = 0
            self.query_rewrite_failures = 0
            self.rewrite_failures_remaining = 0
            self.rewritten_queries.clear()
            self.embedding_inputs.clear()
            self.condition.notify_all()

    def configure(self, payload: dict[str, Any]) -> None:
        with self.condition:
            if payload.get("reset") is True:
                self.reset()
            for kind in ("llm", "embedding", "rerank"):
                hold = payload.get(f"hold_{kind}")
                if hold is not None:
                    self.hold_pending[kind] = max(0, int(hold))
                delay = payload.get(f"delay_{kind}_seconds")
                if delay is not None:
                    self.delay[kind] = max(0.0, float(delay))
            failures = payload.get("rewrite_failures_remaining")
            if failures is not None:
                self.rewrite_failures_remaining = max(0, int(failures))
            if payload.get("release") is True:
                self.release_generation += 1
                self.condition.notify_all()

    @contextmanager
    def track(self, kind: str) -> Iterator[None]:
        with self.condition:
            self.requests[kind] += 1
            self.active[kind] += 1
            self.max_active[kind] = max(
                self.max_active[kind], self.active[kind]
            )
            hold = self.hold_pending[kind] > 0
            if hold:
                self.hold_pending[kind] -= 1
                self.held[kind] += 1
            generation = self.release_generation
            delay = self.delay[kind]
        try:
            if delay:
                time.sleep(delay)
            if hold:
                with self.condition:
                    deadline = time.monotonic() + 120
                    while (
                        generation == self.release_generation
                        and time.monotonic() < deadline
                    ):
                        self.condition.wait(timeout=1)
            yield
        finally:
            with self.condition:
                self.active[kind] -= 1
                if hold:
                    self.held[kind] -= 1

    def fail(self, kind: str) -> None:
        with self.condition:
            self.failures[kind] += 1

    def record_llm(self, category: str, model: str) -> None:
        with self.condition:
            self.chat_categories[category] += 1
            self.models[model] += 1

    def record_rewrite(self, text: str) -> None:
        with self.condition:
            self.query_rewrites += 1
            self.rewritten_queries.append(text)
            del self.rewritten_queries[:-20]

    def record_rewrite_failure(self) -> bool:
        with self.condition:
            if self.rewrite_failures_remaining <= 0:
                return False
            self.rewrite_failures_remaining -= 1
            self.query_rewrite_failures += 1
            self.failures["llm"] += 1
            return True

    def record_embeddings(self, values: list[str]) -> None:
        with self.condition:
            self.embedding_inputs.extend(values)
            del self.embedding_inputs[:-200]

    def snapshot(self) -> dict[str, Any]:
        with self.condition:
            return {
                "requests": dict(self.requests),
                "failures": dict(self.failures),
                "active": dict(self.active),
                "held": dict(self.held),
                "max_concurrency": dict(self.max_active),
                "chat_categories": dict(self.chat_categories),
                "models": dict(self.models),
                "query_rewrites": self.query_rewrites,
                "query_rewrite_failures": self.query_rewrite_failures,
                "rewritten_queries": list(self.rewritten_queries),
                "embedding_inputs": list(self.embedding_inputs),
            }


STATE = _State()


def _chat_completion(content: str, model: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-phase20-e2e",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 8, "completion_tokens": 8, "total_tokens": 16},
    }


def _query_text(prompt: str) -> str:
    match = _CURRENT_QUERY_RE.search(prompt)
    if not match:
        return "e2e rewritten search phrase"
    value = html.unescape(match.group(1).strip())
    return f"{value} e2e rewritten search phrase"


def _source_rows(prompt: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for match in _UNIT_ID_RE.finditer(prompt):
        content = match.group(2).strip()
        content = re.sub(r"^\[[^\]]+\]:\s*", "", content)
        rows.append((match.group(1), content))
    if not rows:
        rows.append(
            (
                "11111111-1111-4111-8111-111111111111",
                "E2E memory fact",
            )
        )
    return rows


def _schema_response(prompt: str) -> str:
    entities = []
    for source_id, content in _source_rows(prompt):
        match = re.search(r"\b([A-Z][A-Za-z]+)\b", content)
        name = match.group(1) if match else "Memory"
        entities.append(
            {
                "name": name,
                "entity_type": "person",
                "description": (
                    f"{name} appears in the isolated Phase 20 memory test."
                ),
                "aliases": [],
                "properties": [
                    {
                        "property_name": "default_property",
                        "value": content,
                        "time": "",
                        "operation": "set",
                        "source_unit_ids": [source_id],
                    }
                ],
            }
        )
    return json.dumps({"entities": entities}, separators=(",", ":"))


def _classify(prompt: str) -> tuple[str, str]:
    lowered = prompt.casefold()
    if "query rewriter for a memory retrieval system" in lowered:
        return "query_rewrite", json.dumps(
            {"rewritten": _query_text(prompt)}, separators=(",", ":")
        )
    if "memory extraction schema expert" in lowered:
        return "schema_selection", json.dumps(
            {
                "selected_entities": [
                    {"entity_type": "person", "relevant_properties": ["all"]}
                ]
            },
            separators=(",", ":"),
        )
    if "you extract comprehensive, retrieval-ready entity properties" in lowered:
        return "schema_extraction", _schema_response(prompt)
    if "memory integration expert" in lowered:
        return "entity_merge", '{"action":"create","relation_candidates":[]}'
    if "memory property merge expert" in lowered:
        return "property_merge", '{"existing":[],"new":[]}'
    if "which memory property" in lowered or "archive" in lowered:
        return "property_delete", '{"archive":[]}'
    return "fallback", "{}"


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.casefold())


def _embedding(text: str) -> list[float]:
    vector = [0.0] * MODEL_DIMENSION
    tokens = _tokens(text)
    if not tokens:
        tokens = [text or "empty"]
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % MODEL_DIMENSION
        vector[index] += 1.0
    return vector


def _rerank(query: str, documents: list[str]) -> list[dict[str, Any]]:
    query_terms = set(_tokens(query))
    results: list[dict[str, Any]] = []
    for index, document in enumerate(documents):
        document_terms = set(_tokens(document))
        overlap = len(query_terms & document_terms)
        score = overlap / max(1, len(query_terms))
        if query.strip() and query.casefold() in document.casefold():
            score = max(score, 0.95)
        results.append({"index": index, "relevance_score": score})
    results.sort(key=lambda item: (-item["relevance_score"], item["index"]))
    return results


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "phase20-e2e-mock/1"

    def _read_payload(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("request body must be a JSON object")
        return value

    def _write_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in {"/health", "/v1/health"}:
            self._write_json(200, {"status": "ok"})
            return
        if self.path == "/stats":
            self._write_json(200, STATE.snapshot())
            return
        self._write_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path == "/control":
            try:
                STATE.configure(self._read_payload())
                self._write_json(200, {"ok": True})
            except Exception as exc:
                self._write_json(400, {"error": f"{type(exc).__name__}: {exc}"})
            return
        if self.path not in {
            "/v1/chat/completions",
            "/v1/embeddings",
            "/v1/rerank",
        }:
            self._write_json(404, {"error": "not found"})
            return

        kind = {
            "/v1/chat/completions": "llm",
            "/v1/embeddings": "embedding",
            "/v1/rerank": "rerank",
        }[self.path]
        try:
            request = self._read_payload()
            with STATE.track(kind):
                if kind == "llm":
                    self._handle_llm(request)
                elif kind == "embedding":
                    self._handle_embedding(request)
                else:
                    self._handle_rerank(request)
        except Exception as exc:
            STATE.fail(kind)
            self._write_json(400, {"error": f"{type(exc).__name__}: {exc}"})

    def _handle_llm(self, request: dict[str, Any]) -> None:
        messages = request.get("messages") or []
        prompt = "\n".join(
            str(message.get("content") or "")
            for message in messages
            if isinstance(message, dict)
        )
        category, content = _classify(prompt)
        if category == "query_rewrite":
            if STATE.record_rewrite_failure():
                self._write_json(503, {"error": {"code": "mock_rewrite_failure"}})
                return
            STATE.record_rewrite(content)
        model = str(request.get("model") or "phase20-e2e")
        STATE.record_llm(category, model)
        self._write_json(200, _chat_completion(content, model))

    def _handle_embedding(self, request: dict[str, Any]) -> None:
        raw_input = request.get("input")
        if isinstance(raw_input, str):
            inputs = [raw_input]
        elif isinstance(raw_input, list) and all(
            isinstance(item, str) for item in raw_input
        ):
            inputs = raw_input
        else:
            raise ValueError("embedding input must be a string or string array")
        STATE.record_embeddings(inputs)
        model = str(request.get("model") or "phase20-e2e-embedding")
        self._write_json(
            200,
            {
                "object": "list",
                "model": model,
                "data": [
                    {
                        "object": "embedding",
                        "index": index,
                        "embedding": _embedding(value),
                    }
                    for index, value in enumerate(inputs)
                ],
                "usage": {"prompt_tokens": len(inputs), "total_tokens": len(inputs)},
            },
        )

    def _handle_rerank(self, request: dict[str, Any]) -> None:
        query = request.get("query")
        documents = request.get("documents")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("rerank query must be a non-empty string")
        if not isinstance(documents, list) or not all(
            isinstance(document, str) for document in documents
        ):
            raise ValueError("rerank documents must be a string array")
        self._write_json(200, {"results": _rerank(query, documents)})

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    ThreadingHTTPServer(("0.0.0.0", 18080), Handler).serve_forever()


if __name__ == "__main__":
    main()
