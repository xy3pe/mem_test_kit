"""Thin HTTP mapping around a MemorySUT implementation."""

from __future__ import annotations

import json
import hmac
from dataclasses import fields, is_dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping

from ..contracts.benchmark import HistoryEvent
from ..contracts.sut import AddRequest, PROTOCOL, SUTScope, SearchRequest
from .observer import snapshot_value
from .protocol import MemorySUT


_MAX_BODY = 16 * 1024 * 1024


def _event(payload: Mapping[str, Any]) -> HistoryEvent:
    return HistoryEvent(
        event_id=str(payload["event_id"]),
        turn_id=str(payload["turn_id"]),
        session_id=str(payload["session_id"]),
        role=str(payload["role"]),
        content=str(payload["content"]),
        timestamp=payload.get("timestamp"),
    )


def _scope(payload: Mapping[str, Any]) -> SUTScope:
    names = {item.name for item in fields(SUTScope)}
    return SUTScope(**{name: payload[name] for name in names})


class SUTRequestHandler(BaseHTTPRequestHandler):
    backend: MemorySUT
    token: str = ""

    def log_message(self, format: str, *args: Any) -> None:
        return None

    def _send(self, status: int, result: Any) -> None:
        body = json.dumps({"protocol": PROTOCOL, "result": snapshot_value(result)}, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        body = json.dumps({"protocol": PROTOCOL, "status": status, "error": message}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        try:
            if self.token and not hmac.compare_digest(
                self.headers.get("Authorization", ""), f"Bearer {self.token}"
            ):
                self._error(401, "unauthorized")
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > _MAX_BODY:
                raise ValueError("request body missing or too large")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, Mapping) or payload.get("protocol") != PROTOCOL:
                raise ValueError("invalid protocol")
            path = self.path.rstrip("/")
            if path == "/v1/identity":
                result = self.backend.describe()
            elif path == "/v1/stores/create":
                result = self.backend.create(_scope(payload["scope"]))
            elif path == "/v1/memories/add":
                result = self.backend.add(AddRequest(
                    scope=_scope(payload["scope"]),
                    request_id=str(payload["request_id"]),
                    event=_event(payload["event"]),
                    history_payload_sha256=str(payload["history_payload_sha256"]),
                ))
            elif path == "/v1/stores/seal":
                result = self.backend.seal(str(payload["store_id"]))
            elif path == "/v1/stores/status":
                result = self.backend.status(str(payload["store_id"]))
            elif path == "/v1/memories/search":
                result = self.backend.search(SearchRequest(
                    store_id=str(payload["store_id"]),
                    query_id=str(payload["query_id"]),
                    retrieval_execution_id=str(payload["retrieval_execution_id"]),
                    question=str(payload["question"]),
                    top_n=int(payload["top_n"]),
                    question_time_ms=payload.get("question_time_ms"),
                ))
            elif path == "/v1/observations/read":
                result = {"observations": list(self.backend.observations(
                    str(payload["store_id"]),
                    after_sequence=int(payload.get("after_sequence", 0)),
                    limit=int(payload.get("limit", 1000)),
                ))}
            elif path == "/v1/stores/delete":
                self.backend.delete(str(payload["store_id"]))
                result = {"deleted": True}
            else:
                self._error(404, "unknown endpoint")
                return
            self._send(200, result)
        except (KeyError, TypeError, ValueError) as error:
            self._error(422, f"invalid SUT request or operation: {type(error).__name__}")
        except Exception as error:
            self._error(500, f"native operation failed: {type(error).__name__}")


def make_server(backend: MemorySUT, host: str = "127.0.0.1", port: int = 0, *, token: str = "") -> ThreadingHTTPServer:
    handler = type("BoundSUTRequestHandler", (SUTRequestHandler,), {"backend": backend, "token": token})

    class ConcurrentThreadingHTTPServer(ThreadingHTTPServer):
        request_queue_size = 128
        daemon_threads = True

    return ConcurrentThreadingHTTPServer((host, port), handler)


__all__ = ["make_server"]
