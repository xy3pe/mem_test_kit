"""Gateway protocol constants and process-neutral helpers."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CACHE_STATUS_HEADER = "X-MemEval-Cache-Status"
CACHE_PROFILE_HEADER = "X-MemEval-Cache-Profile"
CACHE_ACTION_HEADER = "X-MemEval-Cache-Action"
CACHE_KEY_SHA256_HEADER = "X-MemEval-Cache-Key-Sha256"
CORRELATION_ID_HEADER = "X-MemEval-Correlation-Id"
STAGE_HEADER = "X-MemEval-Stage"
REQUEST_TIMEOUT_HEADER = "X-MemEval-Request-Timeout-Ms"
KEY_ID_HEADER = "X-MemEval-Key-Id"
KEY_STATE_HEADER = "X-MemEval-Key-State"
ADMISSION_WAIT_HEADER = "X-MemEval-Admission-Wait-Ms"
UPSTREAM_ELAPSED_HEADER = "X-MemEval-Upstream-Elapsed-Ms"
SCHEDULER_REASON_HEADER = "X-MemEval-Scheduler-Reason"

CACHE_ACTIONS = frozenset({"default", "bypass", "refresh"})

QUOTA_MARKERS = ("budget_exceeded", "budget has been exceeded")
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


class GatewayError(RuntimeError):
    """An error returned as a typed local Gateway HTTP response."""

    def __init__(self, status: int, error_type: str, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.code = code
        self.message = message
        self.recorded = False

    def payload(self) -> dict[str, Any]:
        """Serialize the error into the canonical JSON response body."""
        return {
            "error": {
                "type": self.error_type,
                "code": self.code,
                "message": self.message,
            }
        }


class RequestTooLarge(GatewayError):
    """Raised when a local request exceeds configured body or TPM limits."""

    def __init__(self, message: str) -> None:
        super().__init__(413, "request_too_large", "request_too_large", message)


def bearer_token(headers: Mapping[str, str]) -> str:
    """Extract a Bearer token from HTTP headers, returning empty string if absent."""
    value = str(headers.get("Authorization", "")).strip()
    prefix = "Bearer "
    if not value.startswith(prefix):
        return ""
    return value[len(prefix) :].strip()


def request_timeout_seconds(headers: Mapping[str, str], default_seconds: float) -> float:
    """Parse X-MemEval-Request-Timeout-Ms or fall back to positive default_seconds."""
    raw = str(headers.get(REQUEST_TIMEOUT_HEADER, "")).strip()
    if not raw:
        if default_seconds <= 0:
            raise GatewayError(
                500,
                "gateway_configuration_error",
                "invalid_default_timeout",
                "default request timeout must be positive",
            )
        return float(default_seconds)
    try:
        milliseconds = int(raw)
    except ValueError as exc:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_request_timeout",
            f"{REQUEST_TIMEOUT_HEADER} must be a positive integer",
        ) from exc
    if milliseconds <= 0:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_request_timeout",
            f"{REQUEST_TIMEOUT_HEADER} must be a positive integer",
        )
    return milliseconds / 1000.0


def is_quota_marker(status: int, body: str) -> bool:
    """Return True if an upstream 429 body contains known quota exhaustion markers."""
    if status != 429:
        return False
    lowered = body.lower()
    return any(marker in lowered for marker in QUOTA_MARKERS)


def opaque_sha256(value: str) -> str:
    """Return lowercase hex SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def canonical_json_bytes(value: Any) -> bytes:
    """Encode a JSON value deterministically without NaN/Infinity."""
    text = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return text.encode("utf-8")


def request_stage(headers: Mapping[str, str]) -> str:
    """Return a bounded, non-sensitive stage label supplied by the caller."""
    value = str(headers.get(STAGE_HEADER, "")).strip()
    if not value:
        return ""
    if len(value) > 64 or any(ord(char) < 32 for char in value):
        return "invalid"
    return value


def parse_cache_action(headers: Mapping[str, str]) -> str:
    """Parse X-MemEval-Cache-Action (default | bypass | refresh), fail-closed on unknown values."""
    raw = str(headers.get(CACHE_ACTION_HEADER, "")).strip().lower()
    if not raw:
        return "default"
    if raw not in CACHE_ACTIONS:
        allowed = ", ".join(sorted(CACHE_ACTIONS))
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_cache_action",
            f"unknown {CACHE_ACTION_HEADER} value {raw!r}; expected one of {allowed}",
        )
    return raw


_STRIPPED_RESPONSE_HEADERS = HOP_BY_HOP_HEADERS | frozenset({"content-length", "content-encoding"})


def filtered_response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Strip hop-by-hop and framing headers before relaying an upstream response."""
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in _STRIPPED_RESPONSE_HEADERS
    }


def read_json_file(path: str | Path) -> Any:
    """Read and decode a UTF-8 JSON file."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic_write_json(
    path: str | Path,
    payload: Mapping[str, Any] | list[Any],
    *,
    mode: int = 0o600,
) -> None:
    """Atomically write canonical formatted JSON with fsync and restricted permissions."""
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, output)
    except Exception:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise
