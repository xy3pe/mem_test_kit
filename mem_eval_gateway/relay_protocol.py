"""Public LLM relay configuration schema, header filtering, body parsing, and audit rows."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .shared import GatewayError, RequestTooLarge

RELAY_SERVICE_HEADER = "X-Relay-Service"
RELAY_ADMISSION_WAIT_HEADER = "X-Relay-Admission-Wait-Ms"
RELAY_UPSTREAM_ELAPSED_HEADER = "X-Relay-Upstream-Elapsed-Ms"
RELAY_SERVICE_NAME = "mem-eval-llm-relay"


class RelayConfigError(ValueError):
    """Raised when relay configuration does not match the strict schema."""


@dataclass(frozen=True)
class RelayConfig:
    """Strict schema-1 public LLM relay configuration."""

    schema_version: int
    revision: int
    upstream_base_url: str
    max_upstream_concurrency: int
    request_timeout_seconds: float
    max_body_bytes: int


@dataclass(frozen=True)
class RelayAuditContext:
    """Non-sensitive request outcome fields recorded in relay audit JSONL."""

    route: str
    status: int
    headers: Mapping[str, str]
    admission_wait_ms: float = 0.0
    upstream_elapsed_ms: float = 0.0
    stream_complete: bool = True
    error: str | None = None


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
    """Validate and parse a schema-1 public relay config JSON object."""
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
    """Load and validate a relay JSON config file."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RelayConfigError(f"cannot load relay config: {exc}") from exc
    return parse_relay_config(payload)


def relay_target_url(config: RelayConfig, path: str, query: str = "") -> str:
    """Map an allowlisted relay route to its fixed upstream target URL."""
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
    """Forward only allowlisted caller headers (including caller Authorization)."""
    lookup = {str(name).lower(): str(value) for name, value in headers.items()}
    forwarded: dict[str, str] = {}
    for name in ("Authorization", "Content-Type", "Accept", "User-Agent"):
        value = lookup.get(name.lower())
        if value is not None:
            forwarded[name] = value
    return forwarded


def build_audit_record(config: RelayConfig, context: RelayAuditContext) -> dict[str, Any]:
    """Build a non-sensitive audit row without ever recording caller Authorization values."""
    lookup = {str(name).lower(): str(value) for name, value in context.headers.items()}
    return {
        "timestamp": time.time(),
        "revision": config.revision,
        "route": context.route,
        "status": int(context.status),
        "has_authorization": bool(lookup.get("authorization")),
        "admission_wait_ms": round(float(context.admission_wait_ms), 3),
        "upstream_elapsed_ms": round(float(context.upstream_elapsed_ms), 3),
        "stream_complete": bool(context.stream_complete),
        "error": context.error,
    }


def validate_relay_payload(body: bytes) -> tuple[dict[str, Any], bool]:
    """Validate chat completion JSON payload and return (payload, stream_flag)."""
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


def _consume_chunk_trailers(handler: BaseHTTPRequestHandler) -> None:
    while True:
        trailer = handler.rfile.readline(128)
        if trailer in {b"\r\n", b"\n"}:
            return
        if not trailer:
            raise GatewayError(
                400,
                "invalid_request",
                "invalid_chunked_request",
                "chunked request trailer is incomplete",
            )


def _read_chunked_body(handler: BaseHTTPRequestHandler, maximum: int) -> bytes:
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
            _consume_chunk_trailers(handler)
            break
        if len(chunks) + size > maximum:
            raise RequestTooLarge(f"request body exceeds relay limit of {maximum} bytes")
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


def read_relay_request_body(handler: BaseHTTPRequestHandler, maximum: int) -> bytes:
    """Read a fixed-length or chunked HTTP request body up to maximum bytes."""
    transfer_encoding = handler.headers.get("Transfer-Encoding", "").lower()
    if "chunked" in transfer_encoding:
        return _read_chunked_body(handler, maximum)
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
        raise RequestTooLarge(f"request body exceeds relay limit of {maximum} bytes")
    body = handler.rfile.read(length)
    if len(body) != length:
        raise GatewayError(
            400,
            "invalid_request",
            "incomplete_request_body",
            "request body is incomplete",
        )
    return body
