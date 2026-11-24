from __future__ import annotations

import json
import threading
import unittest

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

from template.evaluation.sut.memos_api import MemOSAPI
from template.evaluation.sut.memos_locomo import MemOSLoCoMoBridge


class _FakeMemOSServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def _handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                query = {
                    key: values[-1]
                    for key, values in parse_qs(parsed.query).items()
                }
                server.requests.append(("GET", parsed.path, query))
                if parsed.path == "/product/scheduler/status":
                    self._json(
                        {
                            "message": "success",
                            "data": [
                                {"task_id": "task-1", "status": "completed"}
                            ],
                        }
                    )
                    return
                self._json({"message": "not found"}, status=404)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                parsed = urlparse(self.path)
                query = {
                    key: values[-1]
                    for key, values in parse_qs(parsed.query).items()
                }
                server.requests.append(("POST", parsed.path, {"query": query, "body": payload}))
                if parsed.path == "/product/add":
                    self._json(
                        {
                            "message": "Memory added successfully",
                            "data": [{"id": "memory-1"}],
                        }
                    )
                    return
                if parsed.path == "/product/search":
                    self._json(
                        {
                            "message": "Search completed successfully",
                            "data": {
                                "text_mem": [
                                    {
                                        "memories": [
                                            {
                                                "id": "memory-1",
                                                "memory": "user moved to Hangzhou",
                                                "metadata": {
                                                    "sources": [
                                                        {
                                                            "chat_time": (
                                                                "2023-05-08T00:00:00Z"
                                                            )
                                                        }
                                                    ]
                                                },
                                            }
                                        ]
                                    }
                                ]
                            },
                        }
                    )
                    return
                if parsed.path == "/product/scheduler/wait":
                    self._json(
                        {
                            "message": "idle",
                            "data": {"timed_out": False},
                        }
                    )
                    return
                self._json({"message": "not found"}, status=404)

            def _json(self, payload: dict[str, Any], *, status: int = 200) -> None:
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return Handler


class MemOSLoCoMoHTTPTests(unittest.TestCase):
    def test_add_wait_search_inspect_cross_real_http(self) -> None:
        server = _FakeMemOSServer()
        server.start()
        self.addCleanup(server.close)
        api = MemOSAPI(server.url)
        bridge = MemOSLoCoMoBridge(
            api=api,
            scope_tag="trial-1",
            task_visibility_timeout_seconds=1.0,
        )
        scope = SimpleNamespace(user="conv_0")
        context = SimpleNamespace(scope=scope)

        added = bridge.add(
            "[user]: I moved to Hangzhou.",
            scope,
            tags=("session_1",),
            system_metadata={"session": "session_1"},
            occurred_at=datetime(2023, 5, 8, tzinfo=timezone.utc),
        )
        result = bridge.search("Where does the user live?", context, top_k=200)
        inspected = bridge.inspect(("memory-1",), scope)

        self.assertEqual(added, [{"id": "memory-1"}])
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0].content, "user moved to Hangzhou")
        self.assertEqual(
            inspected[0].temporal.t_message,
            datetime(2023, 5, 8, tzinfo=timezone.utc),
        )
        paths = [request[1] for request in server.requests]
        self.assertEqual(paths[0], "/product/add")
        self.assertIn("/product/scheduler/status", paths)
        self.assertIn("/product/search", paths)


if __name__ == "__main__":
    unittest.main()
