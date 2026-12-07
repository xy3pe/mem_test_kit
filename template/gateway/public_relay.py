"""Fixed-upstream public LLM relay with caller-supplied key passthrough."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx

from .shared import (
    GatewayError,
    RequestTooLarge,
    filtered_response_headers,
    request_timeout_seconds,
)


RELAY_SERVICE_HEADER = "X-Relay-Service"
RELAY_ADMISSION_WAIT_HEADER = "X-Relay-Admission-Wait-Ms"
RELAY_UPSTREAM_ELAPSED_HEADER = "X-Relay-Upstream-Elapsed-Ms"
RELAY_SERVICE_NAME = "mem2-llm-relay"


class RelayConfigError(ValueError):
    """Raised when relay configuration does not match the strict schema."""


@dataclass(frozen=True)
class RelayConfig:
    schema_version: int
    revision: int
    upstream_base_url: str
    max_upstream_concurrency: int
    request_timeout_seconds: float
    max_body_bytes: int


def _strict_object(payload: Any, fields: set[str], context: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RelayConfigError(f"{context} must be an object")
    missing = sorted(fields - set(payload))
    unknown = sorted(set(payload) - fields)
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing fields: {', '.join(missing)}")
        if unknown:
            details.append(f"unknown fields: {', '.join(unknown)}")
        raise RelayConfigError(f"{context} fields are invalid ({'; '.join(details)})")
    return payload


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RelayConfigError(f"{field} must be a positive integer")
    return value


def _positive_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise RelayConfigError(f"{field} must be a positive number")
    return float(value)


def _normalize_upstream_base_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise RelayConfigError("upstream_base_url must be a non-empty string")
    split = urlsplit(value)
    if split.scheme not in {"http", "https"} or not split.hostname:
        raise RelayConfigError("upstream_base_url must be an HTTP(S) URL")
    if split.username is not None or split.password is not None:
        raise RelayConfigError("upstream_base_url must not contain userinfo")
    if split.query or split.fragment:
        raise RelayConfigError("upstream_base_url must not contain query or fragment")
    path = split.path.rstrip("/")
    if not path.endswith("/v1"):
        raise RelayConfigError("upstream_base_url path must end with /v1")
    return urlunsplit((split.scheme, split.netloc, path, "", ""))


def parse_relay_config(payload: Any) -> RelayConfig:
    fields = {
        "schema_version",
        "revision",
        "upstream_base_url",
        "max_upstream_concurrency",
        "request_timeout_seconds",
        "max_body_bytes",
    }
    value = _strict_object(payload, fields, "relay config")
    if value["schema_version"] != 1:
        raise RelayConfigError("relay config schema_version must be 1")
    return RelayConfig(
        schema_version=1,
        revision=_positive_int(value["revision"], "revision"),
        upstream_base_url=_normalize_upstream_base_url(value["upstream_base_url"]),
        max_upstream_concurrency=_positive_int(
            value["max_upstream_concurrency"],
            "max_upstream_concurrency",
        ),
        request_timeout_seconds=_positive_number(
            value["request_timeout_seconds"],
            "request_timeout_seconds",
        ),
        max_body_bytes=_positive_int(value["max_body_bytes"], "max_body_bytes"),
    )


def load_relay_config(path: str | Path) -> RelayConfig:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RelayConfigError(f"cannot load relay config: {exc}") from exc
    return parse_relay_config(payload)


def relay_target_url(config: RelayConfig, path: str, query: str = "") -> str:
    suffix = {
        "/v1/chat/completions": "/chat/completions",
        "/v1/models": "/models",
    }.get(path)
    if suffix is None:
        raise ValueError(f"unsupported relay route: {path}")
    target = f"{config.upstream_base_url}{suffix}"
    if query:
        target = f"{target}?{query}"
    return target


def build_forward_headers(headers: Mapping[str, str]) -> dict[str, str]:
    lookup = {
        str(name).lower(): str(value)
        for name, value in headers.items()
    }
    forwarded: dict[str, str] = {}
    for name in ("Authorization", "Content-Type", "Accept", "User-Agent"):
        value = lookup.get(name.lower())
        if value is not None:
            forwarded[name] = value
    return forwarded


def build_audit_record(
    config: RelayConfig,
    *,
    route: str,
    status: int,
    headers: Mapping[str, str],
    admission_wait_ms: float,
    upstream_elapsed_ms: float,
    stream_complete: bool,
    error: str | None,
) -> dict[str, Any]:
    lookup = {
        str(name).lower(): str(value)
        for name, value in headers.items()
    }
    return {
        "timestamp": time.time(),
        "revision": config.revision,
        "route": route,
        "status": int(status),
        "has_authorization": bool(lookup.get("authorization")),
        "admission_wait_ms": round(float(admission_wait_ms), 3),
        "upstream_elapsed_ms": round(float(upstream_elapsed_ms), 3),
        "stream_complete": bool(stream_complete),
        "error": error,
    }


def _validate_payload(body: bytes) -> tuple[dict[str, Any], bool]:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_request_body",
            "request body must be a JSON object",
        ) from exc
    if not isinstance(payload, dict):
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_request_body",
            "request body must be a JSON object",
        )
    if not isinstance(payload.get("model"), str) or not payload["model"].strip():
        raise GatewayError(
            400,
            "invalid_request",
            "model_alias_missing",
            "request model must be a non-empty string",
        )
    return payload, payload.get("stream") is True


def _read_request_body(handler: BaseHTTPRequestHandler, maximum: int) -> bytes:
    transfer_encoding = handler.headers.get("Transfer-Encoding", "").lower()
    if "chunked" in transfer_encoding:
        chunks = bytearray()
        while True:
            line = handler.rfile.readline(128)
            if not line:
                raise GatewayError(
                    400,
                    "invalid_request",
                    "invalid_chunked_request",
                    "unexpected end of chunked request",
                )
            try:
                size = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError as exc:
                raise GatewayError(
                    400,
                    "invalid_request",
                    "invalid_chunked_request",
                    "chunk size must be hexadecimal",
                ) from exc
            if size == 0:
                while True:
                    trailer = handler.rfile.readline(128)
                    if trailer in {b"\r\n", b"\n"}:
                        break
                    if not trailer:
                        raise GatewayError(
                            400,
                            "invalid_request",
                            "invalid_chunked_request",
                            "chunked request trailer is incomplete",
                        )
                break
            if len(chunks) + size > maximum:
                raise RequestTooLarge(
                    f"request body exceeds relay limit of {maximum} bytes"
                )
            chunk = handler.rfile.read(size)
            if len(chunk) != size or handler.rfile.read(2) != b"\r\n":
                raise GatewayError(
                    400,
                    "invalid_request",
                    "invalid_chunked_request",
                    "chunked request body is incomplete",
                )
            chunks.extend(chunk)
        if not chunks:
            raise GatewayError(
                400,
                "invalid_request",
                "empty_request_body",
                "request body must not be empty",
            )
        return bytes(chunks)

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
    if length > maximum:
        raise RequestTooLarge(
            f"request body exceeds relay limit of {maximum} bytes"
        )
    body = handler.rfile.read(length)
    if len(body) != length:
        raise GatewayError(
            400,
            "invalid_request",
            "incomplete_request_body",
            "request body is incomplete",
        )
    return body


class PublicRelayHTTPServer(ThreadingHTTPServer):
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
        line = json.dumps(
            record,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        with self._audit_lock:
            descriptor = os.open(
                self.audit_path,
                os.O_APPEND | os.O_CREAT | os.O_WRONLY,
                0o600,
            )
            try:
                os.write(descriptor, line)
            finally:
                os.close(descriptor)

    def server_close(self) -> None:
        try:
            self.client.close()
        finally:
            super().server_close()


class PublicRelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Mem2Relay/1.0"

    @property
    def relay(self) -> PublicRelayHTTPServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        admission_wait_ms: float | None = None,
    ) -> None:
        body = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header(RELAY_SERVICE_HEADER, RELAY_SERVICE_NAME)
        if admission_wait_ms is not None:
            self.send_header(RELAY_ADMISSION_WAIT_HEADER, f"{admission_wait_ms:.3f}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(
        self,
        error: GatewayError,
        *,
        admission_wait_ms: float | None = None,
    ) -> None:
        self._send_json(
            error.status,
            error.payload(),
            admission_wait_ms=admission_wait_ms,
        )

    def _send_upstream_response(
        self,
        response: httpx.Response,
        *,
        admission_wait_ms: float,
        upstream_elapsed_ms: float,
    ) -> None:
        body = response.content
        self.send_response(response.status_code)
        for name, value in filtered_response_headers(dict(response.headers)).items():
            self.send_header(name, value)
        self.send_header(RELAY_SERVICE_HEADER, RELAY_SERVICE_NAME)
        self.send_header(RELAY_ADMISSION_WAIT_HEADER, f"{admission_wait_ms:.3f}")
        self.send_header(RELAY_UPSTREAM_ELAPSED_HEADER, f"{upstream_elapsed_ms:.3f}")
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
        self.send_response(response.status_code)
        for name, value in filtered_response_headers(dict(response.headers)).items():
            self.send_header(name, value)
        self.send_header(RELAY_SERVICE_HEADER, RELAY_SERVICE_NAME)
        self.send_header(RELAY_ADMISSION_WAIT_HEADER, f"{admission_wait_ms:.3f}")
        self.send_header(RELAY_UPSTREAM_ELAPSED_HEADER, f"{upstream_elapsed_ms:.3f}")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()

    def _request_timeout(self) -> float:
        config = self.relay.config
        requested = request_timeout_seconds(
            self.headers,
            config.request_timeout_seconds,
        )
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

    def _proxy(
        self,
        *,
        method: str,
        route: str,
        body: bytes | None = None,
        stream: bool = False,
    ) -> None:
        config = self.relay.config
        started = time.monotonic()
        admission_wait_ms = 0.0
        upstream_elapsed_ms = 0.0
        status = 502
        stream_complete = True
        error: str | None = None
        response_started = False
        admitted = False
        upstream_started: float | None = None
        try:
            timeout_seconds = self._request_timeout()
            deadline = started + timeout_seconds
            wait_seconds = max(0.0, deadline - time.monotonic())
            admitted = self.relay.admission.acquire(timeout=wait_seconds)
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

            split = urlsplit(self.path)
            target = relay_target_url(config, route, split.query)
            headers = build_forward_headers(self.headers)
            headers["Accept-Encoding"] = "identity"
            upstream_started = time.monotonic()
            timeout = self._httpx_timeout(remaining)
            if stream:
                with self.relay.client.stream(
                    method,
                    target,
                    headers=headers,
                    content=body,
                    timeout=timeout,
                ) as response:
                    status = response.status_code
                    headers_elapsed_ms = (time.monotonic() - upstream_started) * 1000.0
                    self._send_stream_headers(
                        response,
                        admission_wait_ms=admission_wait_ms,
                        upstream_elapsed_ms=headers_elapsed_ms,
                    )
                    response_started = True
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
                    except (BrokenPipeError, ConnectionResetError) as exc:
                        stream_complete = False
                        error = type(exc).__name__
                        self.close_connection = True
                    except httpx.TimeoutException:
                        stream_complete = False
                        error = "upstream_timeout"
                        self.close_connection = True
                    except httpx.HTTPError:
                        stream_complete = False
                        error = "upstream_transport_error"
                        self.close_connection = True
            else:
                response = self.relay.client.request(
                    method,
                    target,
                    headers=headers,
                    content=body,
                    timeout=timeout,
                )
                status = response.status_code
                upstream_elapsed_ms = (time.monotonic() - upstream_started) * 1000.0
                self._send_upstream_response(
                    response,
                    admission_wait_ms=admission_wait_ms,
                    upstream_elapsed_ms=upstream_elapsed_ms,
                )
                response_started = True
        except GatewayError as exc:
            status = exc.status
            error = exc.code
            if not response_started:
                try:
                    self._send_error(
                        exc,
                        admission_wait_ms=admission_wait_ms,
                    )
                except (BrokenPipeError, ConnectionResetError):
                    pass
        except httpx.TimeoutException as exc:
            status = 504
            error = "upstream_timeout"
            if not response_started:
                try:
                    self._send_error(
                        GatewayError(
                            504,
                            "upstream_timeout",
                            "upstream_timeout",
                            f"upstream request timed out: {type(exc).__name__}",
                        ),
                        admission_wait_ms=admission_wait_ms,
                    )
                except (BrokenPipeError, ConnectionResetError):
                    pass
        except httpx.HTTPError as exc:
            status = 502
            error = "upstream_transport_error"
            if not response_started:
                try:
                    self._send_error(
                        GatewayError(
                            502,
                            "upstream_transport_error",
                            "upstream_transport_error",
                            f"upstream transport failed: {type(exc).__name__}",
                        ),
                        admission_wait_ms=admission_wait_ms,
                    )
                except (BrokenPipeError, ConnectionResetError):
                    pass
        except (BrokenPipeError, ConnectionResetError) as exc:
            stream_complete = False
            error = type(exc).__name__
            self.close_connection = True
        except Exception:
            status = 500
            error = "unexpected_relay_error"
            if not response_started:
                try:
                    self._send_error(
                        GatewayError(
                            500,
                            "relay_internal_error",
                            "unexpected_relay_error",
                            "unexpected relay error",
                        ),
                        admission_wait_ms=admission_wait_ms,
                    )
                except (BrokenPipeError, ConnectionResetError):
                    pass
        finally:
            if upstream_started is not None:
                upstream_elapsed_ms = (time.monotonic() - upstream_started) * 1000.0
            if admitted:
                self.relay.admission.release()
            self.relay.audit(
                build_audit_record(
                    config,
                    route=route,
                    status=status,
                    headers=self.headers,
                    admission_wait_ms=admission_wait_ms,
                    upstream_elapsed_ms=upstream_elapsed_ms,
                    stream_complete=stream_complete,
                    error=error,
                )
            )

    def _audit_local_error(self, route: str, error: GatewayError) -> None:
        self.relay.audit(
            build_audit_record(
                self.relay.config,
                route=route,
                status=error.status,
                headers=self.headers,
                admission_wait_ms=0.0,
                upstream_elapsed_ms=0.0,
                stream_complete=True,
                error=error.code,
            )
        )

    def do_GET(self) -> None:
        split = urlsplit(self.path)
        if split.path == "/health":
            config = self.relay.config
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": RELAY_SERVICE_NAME,
                    "revision": config.revision,
                },
            )
            return
        if split.path == "/v1/models":
            self._proxy(method="GET", route=split.path)
            return
        error = GatewayError(404, "not_found", "not_found", "route not found")
        self._audit_local_error(split.path, error)
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        split = urlsplit(self.path)
        if split.path != "/v1/chat/completions":
            self._audit_local_error(
                split.path,
                GatewayError(404, "not_found", "not_found", "route not found"),
            )
            self._send_json(404, {"error": "not_found"})
            return
        try:
            body = _read_request_body(self, self.relay.config.max_body_bytes)
            _payload, stream = _validate_payload(body)
        except GatewayError as exc:
            self._audit_local_error(split.path, exc)
            try:
                self._send_error(exc)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self._proxy(
            method="POST",
            route=split.path,
            body=body,
            stream=stream,
        )


def create_server(
    config: RelayConfig,
    *,
    audit_jsonl: str | Path,
    host: str = "127.0.0.1",
    port: int = 0,
    client: httpx.Client | None = None,
) -> PublicRelayHTTPServer:
    return PublicRelayHTTPServer(
        (host, int(port)),
        config=config,
        audit_jsonl=audit_jsonl,
        client=client,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--config", required=True)
    parser.add_argument("--audit-jsonl", required=True)
    return parser


def _run(args: argparse.Namespace) -> int:
    config = load_relay_config(args.config)
    server = create_server(
        config,
        audit_jsonl=args.audit_jsonl,
        host=args.host,
        port=args.port,
    )

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        print(
            f"public llm relay listening host={args.host} port={server.server_port} "
            f"revision={config.revision}",
            flush=True,
        )
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main() -> int:
    try:
        return _run(_parser().parse_args())
    except (OSError, RelayConfigError) as exc:
        print(f"public llm relay error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
