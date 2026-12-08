"""Gateway protocol constants and process-neutral helpers."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping


CACHE_STATUS_HEADER = "X-Mem2-Cache-Status"
CACHE_PROFILE_HEADER = "X-Mem2-Cache-Profile"
CACHE_ACTION_HEADER = "X-Mem2-Cache-Action"
CACHE_KEY_SHA256_HEADER = "X-Mem2-Cache-Key-Sha256"
CORRELATION_ID_HEADER = "X-Mem2-Correlation-Id"
STAGE_HEADER = "X-Mem2-Stage"
REQUEST_TIMEOUT_HEADER = "X-Mem2-Request-Timeout-Ms"
KEY_ID_HEADER = "X-Mem2-Key-Id"
KEY_STATE_HEADER = "X-Mem2-Key-State"
ADMISSION_WAIT_HEADER = "X-Mem2-Admission-Wait-Ms"
UPSTREAM_ELAPSED_HEADER = "X-Mem2-Upstream-Elapsed-Ms"
SCHEDULER_REASON_HEADER = "X-Mem2-Scheduler-Reason"

CACHE_ACTIONS = frozenset({"default", "bypass", "refresh"})

QUOTA_MARKERS = ("budget_exceeded", "budget has been exceeded")
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class GatewayError(RuntimeError):
    """An error that can be returned as a typed local Gateway response."""

    def __init__(self, status: int, error_type: str, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.code = code
        self.message = message

    def payload(self) -> dict[str, Any]:
        return {
            "error": {
                "type": self.error_type,
                "code": self.code,
                "message": self.message,
            }
        }


class RequestTooLarge(GatewayError):
    def __init__(self, message: str) -> None:
        super().__init__(413, "request_too_large", "request_too_large", message)


def bearer_token(headers: Mapping[str, str]) -> str:
    value = str(headers.get("Authorization", "")).strip()
    prefix = "Bearer "
    if not value.startswith(prefix):
        return ""
    return value[len(prefix) :].strip()


def request_timeout_seconds(
    headers: Mapping[str, str], default_seconds: float
) -> float:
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
    if status != 429:
        return False
    lowered = body.lower()
    return any(marker in lowered for marker in QUOTA_MARKERS)


def opaque_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def request_stage(headers: Mapping[str, str]) -> str:
    """Return a bounded, non-sensitive stage label supplied by the caller."""
    value = str(headers.get(STAGE_HEADER, "")).strip()
    if not value:
        return ""
    if len(value) > 64 or any(ord(char) < 32 for char in value):
        return "invalid"
    return value


def parse_cache_action(headers: Mapping[str, str]) -> str:
    """Parse X-Mem2-Cache-Action (default | bypass | refresh), fail-closed on unknown values."""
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


def filtered_response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in HOP_BY_HOP_HEADERS
        and key.lower() not in {"content-length", "content-encoding"}
    }


def read_json_file(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic_write_json(
    path: str | Path, payload: Mapping[str, Any] | list[Any], *, mode: int = 0o600
) -> None:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{os.getpid()}.tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
