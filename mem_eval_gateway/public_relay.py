"""Fixed-upstream public LLM relay HTTP server and CLI entrypoint."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx

from .relay_protocol import (
    RELAY_ADMISSION_WAIT_HEADER,
    RELAY_SERVICE_HEADER,
    RELAY_SERVICE_NAME,
    RELAY_UPSTREAM_ELAPSED_HEADER,
    RelayAuditContext,
    RelayConfig,
    RelayConfigError,
    build_audit_record,
    build_forward_headers,
    load_relay_config,
    parse_relay_config,
    read_relay_request_body,
    relay_target_url,
    validate_relay_payload,
)
from .shared import GatewayError, filtered_response_headers, request_timeout_seconds

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ProxyRequest:
    method: str
    route: str
    body: bytes | None = None
    stream: bool = False


class PublicRelayHTTPServer(ThreadingHTTPServer):
    """Multi-threaded public LLM relay server with bounded upstream concurrency."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256

    def __init__(
        self,
        address: tuple[str, int],
        *,
        config: RelayConfig,
        audit_jsonl: str | Path,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(address, PublicRelayHandler)
        self.config = config
        self.admission = threading.BoundedSemaphore(config.max_upstream_concurrency)
        self.audit_path = Path(audit_jsonl)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_path.touch(mode=0o600, exist_ok=True)
        self.audit_path.chmod(0o600)
        self._audit_lock = threading.Lock()
        self.client = client or httpx.Client(
            limits=httpx.Limits(
                max_connections=config.max_upstream_concurrency,
                max_keepalive_connections=min(20, config.max_upstream_concurrency),
            ),
            follow_redirects=False,
        )

    def audit(self, record: Mapping[str, Any]) -> None:
        """Append one JSONL audit record with 0600 permissions."""
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with self._audit_lock:
            descriptor = os.open(self.audit_path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.write(descriptor, line)
            finally:
                os.close(descriptor)

    def server_close(self) -> None:
        """Close the underlying HTTP client and listening socket."""
        try:
            self.client.close()
        finally:
            super().server_close()


class PublicRelayHandler(BaseHTTPRequestHandler):
    """HTTP request handler for caller-key passthrough LLM relaying."""

    @property
    def request_headers(self) -> Mapping[str, str]:
        """Keep HTTPMessage's case-insensitive lookup and duplicate-header semantics."""
        return cast(Mapping[str, str], self.headers)

    protocol_version = "HTTP/1.1"
    server_version = "MemEvalRelay/2.0"

    @property
    def relay(self) -> PublicRelayHTTPServer:
        """Return the owning PublicRelayHTTPServer."""
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silence default access logs in favor of structured JSONL auditing."""
        _ = (self, format, args)

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        admission_wait_ms: float | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header(RELAY_SERVICE_HEADER, RELAY_SERVICE_NAME)
        if admission_wait_ms is not None:
            self.send_header(RELAY_ADMISSION_WAIT_HEADER, f"{admission_wait_ms:.3f}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_safe(
        self,
        error: GatewayError,
        *,
        admission_wait_ms: float | None = None,
    ) -> None:
        try:
            self._send_json(error.status, error.payload(), admission_wait_ms=admission_wait_ms)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send_upstream_headers(
        self,
        response: httpx.Response,
        *,
        admission_wait_ms: float,
        upstream_elapsed_ms: float,
    ) -> None:
        self.send_response(response.status_code)
        for name, value in filtered_response_headers(dict(response.headers)).items():
            self.send_header(name, value)
        self.send_header(RELAY_SERVICE_HEADER, RELAY_SERVICE_NAME)
        self.send_header(RELAY_ADMISSION_WAIT_HEADER, f"{admission_wait_ms:.3f}")
        self.send_header(RELAY_UPSTREAM_ELAPSED_HEADER, f"{upstream_elapsed_ms:.3f}")

    def _send_upstream_response(
        self,
        response: httpx.Response,
        *,
        admission_wait_ms: float,
        upstream_elapsed_ms: float,
    ) -> None:
        body = response.content
        self._send_upstream_headers(
            response,
            admission_wait_ms=admission_wait_ms,
            upstream_elapsed_ms=upstream_elapsed_ms,
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_stream_headers(
        self,
        response: httpx.Response,
        *,
        admission_wait_ms: float,
        upstream_elapsed_ms: float,
    ) -> None:
        self._send_upstream_headers(
            response,
            admission_wait_ms=admission_wait_ms,
            upstream_elapsed_ms=upstream_elapsed_ms,
        )
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()

    def _request_timeout(self) -> float:
        config = self.relay.config
        requested = request_timeout_seconds(self.request_headers, config.request_timeout_seconds)
        return min(requested, config.request_timeout_seconds)

    @staticmethod
    def _httpx_timeout(remaining: float) -> httpx.Timeout:
        return httpx.Timeout(
            remaining,
            connect=min(remaining, 10.0),
            read=remaining,
            write=remaining,
            pool=remaining,
        )

    def _stream_chunks(self, response: httpx.Response) -> tuple[bool, str | None]:
        try:
            for chunk in response.iter_raw():
                if not chunk:
                    continue
                self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return True, None
        except (BrokenPipeError, ConnectionResetError) as exc:
            self.close_connection = True
            return False, type(exc).__name__
        except httpx.TimeoutException:
            self.close_connection = True
            return False, "upstream_timeout"
        except httpx.HTTPError:
            self.close_connection = True
            return False, "upstream_transport_error"

    def _dispatch_upstream(
        self,
        req: _ProxyRequest,
        *,
        remaining: float,
        admission_wait_ms: float,
    ) -> tuple[int, bool, str | None, bool, float]:
        config = self.relay.config
        split = urlsplit(self.path)
        target = relay_target_url(config, req.route, split.query)
        headers = build_forward_headers(self.request_headers)
        headers["Accept-Encoding"] = "identity"
        upstream_started = time.monotonic()
        timeout = self._httpx_timeout(remaining)
        if req.stream:
            with self.relay.client.stream(
                req.method,
                target,
                headers=headers,
                content=req.body,
                timeout=timeout,
            ) as response:
                headers_elapsed_ms = (time.monotonic() - upstream_started) * 1000.0
                self._send_stream_headers(
                    response,
                    admission_wait_ms=admission_wait_ms,
                    upstream_elapsed_ms=headers_elapsed_ms,
                )
                complete, err = self._stream_chunks(response)
                elapsed = (time.monotonic() - upstream_started) * 1000.0
                return response.status_code, complete, err, True, elapsed
        response = self.relay.client.request(
            req.method,
            target,
            headers=headers,
            content=req.body,
            timeout=timeout,
        )
        elapsed = (time.monotonic() - upstream_started) * 1000.0
        self._send_upstream_response(
            response,
            admission_wait_ms=admission_wait_ms,
            upstream_elapsed_ms=elapsed,
        )
        return response.status_code, True, None, True, elapsed

    def _handle_proxy_exception(
        self,
        exc: Exception,
        *,
        response_started: bool,
        admission_wait_ms: float,
    ) -> tuple[int, bool, str]:
        if isinstance(exc, GatewayError):
            if not response_started:
                self._send_error_safe(exc, admission_wait_ms=admission_wait_ms)
            return exc.status, True, exc.code
        if isinstance(exc, httpx.TimeoutException):
            err = GatewayError(
                504,
                "upstream_timeout",
                "upstream_timeout",
                f"upstream request timed out: {type(exc).__name__}",
            )
            if not response_started:
                self._send_error_safe(err, admission_wait_ms=admission_wait_ms)
            return 504, True, "upstream_timeout"
        if isinstance(exc, httpx.HTTPError):
            err = GatewayError(
                502,
                "upstream_transport_error",
                "upstream_transport_error",
                f"upstream transport failed: {type(exc).__name__}",
            )
            if not response_started:
                self._send_error_safe(err, admission_wait_ms=admission_wait_ms)
            return 502, True, "upstream_transport_error"
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            self.close_connection = True
            return 502, False, type(exc).__name__
        if not response_started:
            self._send_error_safe(
                GatewayError(
                    500,
                    "relay_internal_error",
                    "unexpected_relay_error",
                    "unexpected relay error",
                ),
                admission_wait_ms=admission_wait_ms,
            )
        return 500, True, "unexpected_relay_error"

    def _proxy(self, req: _ProxyRequest) -> None:
        config = self.relay.config
        started = time.monotonic()
        admission_wait_ms = 0.0
        upstream_elapsed_ms = 0.0
        status = 502
        stream_complete = True
        error: str | None = None
        response_started = False
        admitted = False
        try:
            deadline = started + self._request_timeout()
            admitted = self.relay.admission.acquire(timeout=max(0.0, deadline - time.monotonic()))
            admission_wait_ms = (time.monotonic() - started) * 1000.0
            if not admitted:
                raise GatewayError(
                    503,
                    "relay_overloaded",
                    "relay_overloaded",
                    "relay admission timed out",
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GatewayError(
                    503,
                    "relay_overloaded",
                    "relay_overloaded",
                    "relay request budget expired during admission",
                )
            (
                status,
                stream_complete,
                error,
                response_started,
                upstream_elapsed_ms,
            ) = self._dispatch_upstream(
                req,
                remaining=remaining,
                admission_wait_ms=admission_wait_ms,
            )
        except Exception as exc:  # noqa: BLE001
            status, stream_complete, error = self._handle_proxy_exception(
                exc,
                response_started=response_started,
                admission_wait_ms=admission_wait_ms,
            )
        finally:
            if admitted:
                self.relay.admission.release()
            self.relay.audit(
                build_audit_record(
                    config,
                    RelayAuditContext(
                        route=req.route,
                        status=status,
                        headers=self.request_headers,
                        admission_wait_ms=admission_wait_ms,
                        upstream_elapsed_ms=upstream_elapsed_ms,
                        stream_complete=stream_complete,
                        error=error,
                    ),
                )
            )

    def _audit_local_error(self, route: str, error: GatewayError) -> None:
        self.relay.audit(
            build_audit_record(
                self.relay.config,
                RelayAuditContext(
                    route=route,
                    status=error.status,
                    headers=self.request_headers,
                    error=error.code,
                ),
            )
        )

    def do_GET(self) -> None:  # noqa: N802
        """Handle public /health and caller-key /v1/models passthrough."""
        split = urlsplit(self.path)
        if split.path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": RELAY_SERVICE_NAME,
                    "revision": self.relay.config.revision,
                },
            )
            return
        if split.path == "/v1/models":
            self._proxy(_ProxyRequest(method="GET", route=split.path))
            return
        error = GatewayError(404, "not_found", "not_found", "route not found")
        self._audit_local_error(split.path, error)
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        """Handle /v1/chat/completions caller-key passthrough (buffered or SSE stream)."""
        split = urlsplit(self.path)
        if split.path != "/v1/chat/completions":
            self._audit_local_error(
                split.path,
                GatewayError(404, "not_found", "not_found", "route not found"),
            )
            self._send_json(404, {"error": "not_found"})
            return
        try:
            body = read_relay_request_body(self, self.relay.config.max_body_bytes)
            _payload, stream = validate_relay_payload(body)
        except GatewayError as exc:
            self._audit_local_error(split.path, exc)
            self._send_error_safe(exc)
            return
        self._proxy(_ProxyRequest(method="POST", route=split.path, body=body, stream=stream))


def create_server(
    config: RelayConfig,
    *,
    audit_jsonl: str | Path,
    host: str = "127.0.0.1",
    port: int = 0,
    client: httpx.Client | None = None,
) -> PublicRelayHTTPServer:
    """Create a PublicRelayHTTPServer instance."""
    return PublicRelayHTTPServer(
        (host, int(port)),
        config=config,
        audit_jsonl=audit_jsonl,
        client=client,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("MEM_EVAL_RELAY_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("MEM_EVAL_RELAY_PORT", "0") or 0))
    parser.add_argument("--config", default=os.getenv("MEM_EVAL_RELAY_CONFIG", ""))
    parser.add_argument("--audit-jsonl", default=os.getenv("MEM_EVAL_RELAY_AUDIT_JSONL", ""))
    return parser


def _run(args: argparse.Namespace) -> int:
    if args.port <= 0:
        raise RelayConfigError("relay port must be provided via --port or MEM_EVAL_RELAY_PORT")
    if not args.config:
        raise RelayConfigError(
            "relay config must be provided via --config or MEM_EVAL_RELAY_CONFIG"
        )
    if not args.audit_jsonl:
        raise RelayConfigError(
            "audit path must be provided via --audit-jsonl or MEM_EVAL_RELAY_AUDIT_JSONL"
        )
    config = load_relay_config(args.config)
    server = create_server(config, audit_jsonl=args.audit_jsonl, host=args.host, port=args.port)

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        LOGGER.info(
            "public llm relay listening host=%s port=%s revision=%s",
            args.host,
            server.server_port,
            config.revision,
        )
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main() -> int:
    """CLI entrypoint for the standalone public LLM relay."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return _run(_parser().parse_args())
    except (OSError, RelayConfigError) as exc:
        LOGGER.error("public llm relay error: %s", exc)
        sys.stderr.write(f"public llm relay error: {exc}\n")
        return 2


__all__ = [
    "RELAY_ADMISSION_WAIT_HEADER",
    "RELAY_SERVICE_HEADER",
    "RELAY_SERVICE_NAME",
    "RELAY_UPSTREAM_ELAPSED_HEADER",
    "PublicRelayHTTPServer",
    "PublicRelayHandler",
    "RelayAuditContext",
    "RelayConfig",
    "RelayConfigError",
    "build_audit_record",
    "build_forward_headers",
    "create_server",
    "load_relay_config",
    "main",
    "parse_relay_config",
    "relay_target_url",
]

if __name__ == "__main__":
    raise SystemExit(main())
