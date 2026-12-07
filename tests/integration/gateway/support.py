from __future__ import annotations

import json
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeUpstream:
    def __init__(self, *, base_path: str = "/v1/test") -> None:
        self.status = 200
        self.body = b'{"ok":true}'
        self.content_type = "application/json"
        self.delay_seconds = 0.0
        self.base_path = base_path
        self.stream_chunks: tuple[bytes, ...] = ()
        self.hold_after_first_stream_chunk = False
        self.release_stream = threading.Event()
        self.release_stream.set()
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}{self.base_path}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def reply(
        self,
        status: int,
        payload: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
        delay_seconds: float = 0.0,
        stream_chunks: tuple[bytes, ...] = (),
        hold_after_first_stream_chunk: bool = False,
    ) -> None:
        self.status = status
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.body = raw_body if raw_body is not None else json.dumps(payload or {}).encode()
        self.content_type = content_type
        self.stream_chunks = stream_chunks
        self.hold_after_first_stream_chunk = hold_after_first_stream_chunk
        if hold_after_first_stream_chunk:
            self.release_stream.clear()
        else:
            self.release_stream.set()

    def _record_request(self, handler: BaseHTTPRequestHandler, body: bytes = b"") -> None:
        self.requests.append(
            {
                "method": handler.command,
                "path": handler.path,
                "headers": dict(handler.headers),
                "body": body,
            }
        )

    def _reply(self, handler: BaseHTTPRequestHandler) -> None:
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        if self.stream_chunks:
            handler.send_response(self.status)
            handler.send_header("Content-Type", self.content_type)
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            for index, chunk in enumerate(self.stream_chunks):
                if index == 1 and self.hold_after_first_stream_chunk:
                    self.release_stream.wait(timeout=5)
                handler.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                handler.wfile.write(chunk)
                handler.wfile.write(b"\r\n")
                handler.wfile.flush()
            handler.wfile.write(b"0\r\n\r\n")
            handler.wfile.flush()
            return
        handler.send_response(self.status)
        handler.send_header("Content-Type", self.content_type)
        handler.send_header("Content-Length", str(len(self.body)))
        handler.end_headers()
        handler.wfile.write(self.body)

    def _handler(self):
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                upstream._record_request(self, self.rfile.read(length))
                upstream._reply(self)

            def do_GET(self) -> None:
                upstream._record_request(self)
                upstream._reply(self)

        return Handler
