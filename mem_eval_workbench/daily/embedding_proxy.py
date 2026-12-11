"""Loopback OpenAI-compatible ``/v1/embeddings`` proxy backed by ``LocalTransport``."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mem_eval_workbench.daily.telemetry_scope import telemetry_scope


@dataclass(frozen=True)
class CachedEmbeddingProxyOptions:
    """Configuration for ``CachedEmbeddingProxy``."""

    upstream_base_url: str
    expected_model: str
    event_log_path: Path
    scope_provider: Callable[[], Mapping[str, Any]]
    upstream_transport: Any = None
    cache_mode_value: str | None = None
    dimensions: int = 1024
    timeout_seconds: float = 120.0
    api_key: str | None = None


class CachedEmbeddingProxy:
    """Loopback OpenAI-compatible ``/v1/embeddings`` proxy backed by ``LocalTransport``."""

    def __init__(
        self,
        *,
        transport_factory: Callable[..., Any],
        options: CachedEmbeddingProxyOptions | None = None,
        **kwargs: Any,
    ) -> None:
        opts = options if options is not None else CachedEmbeddingProxyOptions(**kwargs)
        self.upstream_url = opts.upstream_base_url.rstrip("/") + "/embeddings"
        self.expected_model = opts.expected_model
        self.event_log_path = opts.event_log_path
        self.scope_provider = opts.scope_provider
        self.timeout_seconds = opts.timeout_seconds
        self.api_key = (
            opts.api_key.strip()
            if opts.api_key is not None
            else os.getenv("EMBED_API_KEY", "").strip()
        )
        self.transport = transport_factory(
            upstream=opts.upstream_transport,
            event_log_path=opts.event_log_path,
            embedding_cache_mode=opts.cache_mode_value,
            embedding_dimensions=opts.dimensions,
        )
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        """Return the loopback ``/v1`` base URL once started."""
        if self._server is None:
            raise RuntimeError("CachedEmbeddingProxy is not started")
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def _handle_request(
        self,
        path: str,
        raw_body: bytes,
        auth_header: str | None,
    ) -> tuple[int, bytes]:
        if path != "/v1/embeddings":
            return 404, json.dumps({"error": "not_found"}).encode()
        try:
            payload = json.loads(raw_body)
        except (ValueError, UnicodeDecodeError):
            return 400, json.dumps({"error": "invalid_json"}).encode()
        if not isinstance(payload, dict) or "input" not in payload:
            return 400, json.dumps({"error": "invalid_embedding_payload"}).encode()
        if self.expected_model and payload.get("model") != self.expected_model:
            return 400, json.dumps({"error": f"unexpected model: {payload.get('model')}"}).encode()
        send_dims = os.getenv("MINI8_EMBED_SEND_DIMENSIONS", "false").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not send_dims and "dimensions" in payload:
            payload = {k: v for k, v in payload.items() if k != "dimensions"}
        scope = self.scope_provider() or {}
        headers = {"X-MemEval-Stage": "embedding", "Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        elif auth_header:
            headers["Authorization"] = auth_header
        try:
            with telemetry_scope(
                phase=scope.get("phase"),
                source_id=scope.get("source_id"),
                history_id=scope.get("history_id"),
                query_id=scope.get("query_id"),
                top_k=scope.get("top_k"),
            ):
                resp = self.transport.post_json(
                    self.upstream_url,
                    headers=headers,
                    payload=payload,
                    timeout=self.timeout_seconds,
                )
            return resp.status_code, resp.body
        except Exception as exc:  # noqa: BLE001
            return 502, json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode()

    def start(self) -> CachedEmbeddingProxy:
        """Start the loopback HTTP server on an ephemeral port."""
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                _ = self
                del args

            def _send_json(self, code: int, body: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                raw_len = self.headers.get("Content-Length")
                try:
                    content_length = int(raw_len) if raw_len is not None else -1
                except ValueError:
                    content_length = -1
                if content_length < 0:
                    self._send_json(
                        400, json.dumps({"error": "missing_or_invalid_content_length"}).encode()
                    )
                    return
                code, body = outer._handle_request(  # pylint: disable=protected-access
                    self.path,
                    self.rfile.read(content_length),
                    self.headers.get("Authorization"),
                )
                self._send_json(code, body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        """Shut down the loopback HTTP server cleanly."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self._thread = None

    def __enter__(self) -> CachedEmbeddingProxy:
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.close()


__all__ = ["CachedEmbeddingProxy", "CachedEmbeddingProxyOptions"]
