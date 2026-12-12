"""Provider-neutral HTTP server and request handler over GatewayRuntime."""

from __future__ import annotations

import json
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from mem_eval_gateway.shared import (
    ADMISSION_WAIT_HEADER,
    CACHE_ACTION_HEADER,
    CACHE_KEY_SHA256_HEADER,
    CACHE_STATUS_HEADER,
    KEY_ID_HEADER,
    KEY_STATE_HEADER,
    SCHEDULER_REASON_HEADER,
    UPSTREAM_ELAPSED_HEADER,
    GatewayError,
    RequestTooLarge,
    bearer_token,
)

from .forwarder import GatewayRuntime
from .models import ForwardResult


def read_business_body(handler: Any, *, max_bytes: int = 64 * 1024 * 1024) -> bytes:
    """Read and size-check a non-empty HTTP request body."""
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError as exc:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_content_length",
            "Content-Length must be an integer",
        ) from exc
    if length <= 0:
        raise GatewayError(
            400,
            "invalid_request",
            "empty_request_body",
            "request body must not be empty",
        )
    if length > max_bytes:
        raise RequestTooLarge(f"request body exceeds local Gateway limit of {max_bytes} bytes")
    return handler.rfile.read(length)


def authorize_runtime(runtime: GatewayRuntime, headers: Mapping[str, str]) -> str:
    """Authenticate the local Bearer token against runtime.local_tokens."""
    token = bearer_token(headers)
    if not runtime.is_authorized(token):
        raise GatewayError(
            401,
            "unauthorized",
            "invalid_local_token",
            "invalid local Gateway token",
        )
    return token


class GatewayHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server bound to one GatewayRuntime."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256
    runtime: GatewayRuntime


class GatewayRequestHandler(BaseHTTPRequestHandler):
    """Provider-neutral HTTP listener over one GatewayRuntime."""

    @property
    def request_headers(self) -> Mapping[str, str]:
        """Keep HTTPMessage's case-insensitive lookup and duplicate-header semantics."""
        return cast(Mapping[str, str], self.headers)

    protocol_version = "HTTP/1.1"
    server_version = "MemEvalGateway/2.0"

    @property
    def runtime(self) -> GatewayRuntime:
        """Return the owning GatewayRuntime attached to the server."""
        return self.server.runtime  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silence default stderr access logs (structured JSONL audit is canonical)."""
        _ = (self, format, args)

    def _parse_drain_timeout(self, query_string: str) -> float:
        _ = self
        query = parse_qs(query_string)
        raw_timeout = (query.get("timeout_seconds") or ["30"])[0]
        try:
            timeout_seconds = float(raw_timeout)
        except ValueError as exc:
            raise GatewayError(
                400,
                "invalid_request",
                "invalid_drain_timeout",
                "timeout_seconds must be a positive number",
            ) from exc
        if timeout_seconds <= 0:
            raise GatewayError(
                400,
                "invalid_request",
                "invalid_drain_timeout",
                "timeout_seconds must be a positive number",
            )
        return timeout_seconds

    def do_GET(self) -> None:  # noqa: N802
        """Handle public /health and authenticated /metrics endpoints."""
        path = urlsplit(self.path).path
        try:
            if path == "/health":
                health = self.runtime.health()
                self._send_json(200 if health["ready"] else 503, health, scheduler_reason="health")
                return
            if path == "/metrics":
                authorize_runtime(self.runtime, self.request_headers)
                self._send_json(200, self.runtime.snapshot(), scheduler_reason="metrics")
                return
            raise GatewayError(404, "not_found", "not_found", "route not found")
        except GatewayError as exc:
            self.runtime.record_local_error(exc, self.request_headers)
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            self.runtime.record_unexpected_error(exc, self.request_headers)
            self._send_error(
                GatewayError(
                    500,
                    "gateway_internal_error",
                    "unexpected_gateway_error",
                    "unexpected Gateway error",
                )
            )

    def do_POST(self) -> None:  # noqa: N802
        """Handle authenticated admin and business forwarding POST routes."""
        split = urlsplit(self.path)
        try:
            authorize_runtime(self.runtime, self.request_headers)
            if split.path == "/metrics/reset":
                self.runtime.reset_metrics()
                self._send_json(200, {"ok": True}, scheduler_reason="metrics_reset")
                return
            if split.path == "/admin/drain":
                timeout_seconds = self._parse_drain_timeout(split.query)
                drained = self.runtime.begin_drain(timeout_seconds)
                self._send_json(
                    200,
                    {
                        "ok": drained,
                        "provider": self.runtime.provider,
                        "draining": True,
                        "inflight": self.runtime.admission.snapshot()["active"],
                    },
                    scheduler_reason="drain",
                )
                return
            if split.path == self.business_path:
                body = read_business_body(self)
                estimated_tokens = self.estimate_tokens(body)
                result = self.runtime.forward(
                    body, self.request_headers, estimated_tokens=estimated_tokens
                )
                self._send_upstream(result)
                return
            raise GatewayError(404, "not_found", "not_found", "route not found")
        except GatewayError as exc:
            self.runtime.record_local_error(exc, self.request_headers)
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            self.runtime.record_unexpected_error(exc, self.request_headers)
            self._send_error(
                GatewayError(
                    500,
                    "gateway_internal_error",
                    "unexpected_gateway_error",
                    "unexpected Gateway error",
                )
            )

    @property
    def business_path(self) -> str:
        """Return the business endpoint path served by this handler."""
        return self.runtime.business_path

    def estimate_tokens(self, body: bytes) -> int:
        """Estimate request tokens prior to upstream forwarding (default 1)."""
        _ = (self, body)
        return 1

    def _send_upstream(self, result: ForwardResult) -> None:
        self.send_response(result.status)
        for name, value in result.headers.items():
            if name.lower() in {"content-length", "content-encoding"}:
                continue
            self.send_header(name, value)
        self.send_header(CACHE_STATUS_HEADER, result.cache_status)
        self.send_header(CACHE_ACTION_HEADER, result.cache_action)
        if result.cache_key_sha256:
            self.send_header(CACHE_KEY_SHA256_HEADER, result.cache_key_sha256)
        self.send_header(KEY_ID_HEADER, result.key_id)
        self.send_header(KEY_STATE_HEADER, result.key_state)
        self.send_header(ADMISSION_WAIT_HEADER, f"{result.admission_wait_ms:.3f}")
        self.send_header(UPSTREAM_ELAPSED_HEADER, f"{result.upstream_elapsed_ms:.3f}")
        self.send_header(SCHEDULER_REASON_HEADER, result.scheduler_reason)
        self.send_header("Content-Length", str(len(result.body)))
        self.end_headers()
        self.wfile.write(result.body)

    def _send_error(self, error: GatewayError) -> None:
        self._send_json(error.status, error.payload(), scheduler_reason="gateway_local_error")

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        scheduler_reason: str,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header(CACHE_STATUS_HEADER, "bypass")
        self.send_header(SCHEDULER_REASON_HEADER, scheduler_reason)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
