"""Loopback FakeUpstream test server supporting buffered and streaming HTTP replies."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeUpstream:
    """Thread-safe loopback mock HTTP upstream for Gateway integration tests."""

    def __init__(self) -> None:
        self.status = 200
        self.body = b'{"ok":true}'
        self.content_type = "application/json"
        self.delay_seconds = 0.0
        self.stream_chunks: tuple[bytes, ...] | None = None
        self.hold_after_first_stream_chunk = False
        self.release_stream = threading.Event()
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        """Return base /v1 URL for this mock upstream."""
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def start(self) -> None:
        """Start the background loopback HTTP server."""
        self._thread.start()

    def close(self) -> None:
        """Shut down and close the background loopback HTTP server."""
        self.release_stream.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def reply(
        self,
        status: int,
        payload: dict[str, Any] | None = None,
        *,
        raw_body: bytes | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        """Configure the next buffered response status, body, and optional delay."""
        self.status = status
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.body = raw_body if raw_body is not None else json.dumps(payload or {}).encode()
        self.content_type = "application/json"
        self.stream_chunks = None
        self.hold_after_first_stream_chunk = False
        self.release_stream.clear()

    def reply_stream(
        self,
        status: int,
        chunks: tuple[bytes, ...],
        *,
        content_type: str = "text/event-stream",
        hold_after_first: bool = False,
    ) -> None:
        """Configure the next chunked streaming response."""
        self.status = status
        self.delay_seconds = 0.0
        self.body = b""
        self.content_type = content_type
        self.stream_chunks = chunks
        self.hold_after_first_stream_chunk = hold_after_first
        self.release_stream.clear()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (self, format, args)

            def _send_configured_reply(self) -> None:
                if upstream.delay_seconds and upstream.release_stream.wait(
                    timeout=upstream.delay_seconds
                ):
                    return
                if upstream.stream_chunks is not None:
                    self.send_response(upstream.status)
                    self.send_header("Content-Type", upstream.content_type)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for index, chunk in enumerate(upstream.stream_chunks):
                        self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                        self.wfile.write(chunk)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                        if index == 0 and upstream.hold_after_first_stream_chunk:
                            upstream.release_stream.wait(timeout=5)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return
                self.send_response(upstream.status)
                self.send_header("Content-Type", upstream.content_type)
                self.send_header("Content-Length", str(len(upstream.body)))
                self.end_headers()
                self.wfile.write(upstream.body)

            def do_GET(self) -> None:  # noqa: N802
                upstream.requests.append(
                    {"method": "GET", "path": self.path, "headers": dict(self.headers), "body": b""}
                )
                self._send_configured_reply()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                upstream.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": self.rfile.read(length),
                    }
                )
                self._send_configured_reply()

        return Handler
