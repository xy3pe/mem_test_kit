#!/usr/bin/env python3
"""Minimal LLM/rerank upstream used only by the isolated Phase 17 E2E test."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import Counter
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_COUNTS: Counter[str] = Counter()
_LOCK = threading.Lock()
_UNIT_ID_RE = re.compile(r"\[unit_id=([^\]\r\n]+)\]")


def _rerank_results(query: str, documents: Sequence[str]) -> list[dict[str, Any]]:
    query_terms = set(re.findall(r"[a-z0-9]+", query.casefold()))
    results: list[dict[str, Any]] = []
    for index, document in enumerate(documents):
        document_terms = set(re.findall(r"[a-z0-9]+", document.casefold()))
        overlap = len(query_terms & document_terms)
        score = overlap / max(1, len(query_terms))
        results.append({"index": index, "relevance_score": score})
    return results


def _chat_completion(content: str, model: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-phase17-mock",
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
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _classify_and_respond(prompt: str) -> tuple[str, str]:
    if "memory extraction schema expert" in prompt:
        return (
            "schema_selection",
            json.dumps(
                {
                    "selected_entities": [
                        {"entity_type": "person", "relevant_properties": ["all"]}
                    ]
                },
                separators=(",", ":"),
            ),
        )
    if "You extract comprehensive, retrieval-ready entity properties" in prompt:
        source_ids = _UNIT_ID_RE.findall(prompt)
        if not source_ids:
            raise ValueError("schema extraction prompt contains no unit_id")
        return (
            "schema_extraction",
            json.dumps(
                {
                    "entities": [
                        {
                            "name": "Mia",
                            "entity_type": "person",
                            "description": "Fictional user in isolated Phase 17 verification",
                            "aliases": [],
                            "properties": [
                                {
                                    "property_name": "location_event",
                                    "value": "In 2025, Mia moved from Beijing to Hangzhou",
                                    "time": "2025",
                                    "operation": "set",
                                    "source_unit_ids": [source_ids[0]],
                                },
                                {
                                    "property_name": "preference",
                                    "value": "As of 2025, Mia prefers Longjing tea from Hangzhou",
                                    "time": "2025",
                                    "operation": "set",
                                    "source_unit_ids": [source_ids[0]],
                                },
                            ],
                        }
                    ]
                },
                separators=(",", ":"),
            ),
        )
    if "memory integration expert" in prompt:
        return "entity_merge", '{"action":"create","relation_candidates":[]}'
    if "memory property merge expert" in prompt:
        return "property_merge", '{"existing":[],"new":[]}'
    if "Which memory property" in prompt or "archive" in prompt.lower():
        return "property_delete", '{"archive":[]}'
    if "Where did Mia move" in prompt or "memory" in prompt.lower():
        return "query_rewrite", "Mia moved from Beijing to Hangzhou in 2025 Longjing tea"
    return "fallback", prompt


class Handler(BaseHTTPRequestHandler):
    server_version = "phase17-mock/1"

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
            with _LOCK:
                self._write_json(200, {"counts": dict(_COUNTS)})
            return
        self._write_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path not in {"/v1/chat/completions", "/chat/completions", "/v1/rerank"}:
            self._write_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/v1/rerank":
                query = str(request.get("query") or "")
                documents = request.get("documents") or []
                if not query or not isinstance(documents, list):
                    raise ValueError("rerank query/documents are invalid")
                with _LOCK:
                    _COUNTS["rerank"] += 1
                self._write_json(200, {"results": _rerank_results(query, documents)})
                return

            messages = request.get("messages") or []
            prompt = "\n".join(
                str(message.get("content") or "") for message in messages
            )
            category, content = _classify_and_respond(prompt)
            with _LOCK:
                _COUNTS[category] += 1
            print(
                json.dumps(
                    {
                        "category": category,
                        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                    },
                    separators=(",", ":"),
                ),
                flush=True,
            )
            self._write_json(
                200,
                _chat_completion(content, str(request.get("model") or "phase17-mock")),
            )
        except Exception as exc:
            self._write_json(400, {"error": f"{type(exc).__name__}: {exc}"})

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", 18080), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
