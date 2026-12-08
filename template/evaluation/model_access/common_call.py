"""Shared model-call context, transport, failure types, and audit helpers."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import random
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Mapping, TextIO

import httpx


def _metadata_session_ids(
    metadata: Mapping[str, object], name: str
) -> tuple[str, ...]:
    raw = metadata.get(name, ())
    values = raw if isinstance(raw, (list, tuple)) else (raw,)
    result: list[str] = []
    for value in values:
        nested = value if isinstance(value, (list, tuple)) else (value,)
        for item in nested:
            text = str(item).strip()
            if not text:
                continue
            for part in text.split(","):
                session_id = part.strip()
                if session_id and session_id not in result:
                    result.append(session_id)
    return tuple(result)


class FailureClass(str, Enum):
    RATE_LIMITED = "rate_limited"
    QUOTA_EXCEEDED = "quota_exceeded"
    AUTH_FAILED = "auth_failed"
    TRANSIENT_UPSTREAM = "transient_upstream"
    EMPTY_OUTPUT = "empty_output"
    CONTENT_POLICY_REJECTED = "content_policy_rejected"
    POOL_UNAVAILABLE = "pool_unavailable"
    INVALID_REQUEST = "invalid_request"
    LENGTH_TRUNCATED = "length_truncated"
    PROTOCOL_INVALID = "protocol_invalid"
    PARSE_FAILURE = "parse_failure"


@dataclass(frozen=True)
class ModelCallContext:
    run_id: str = ""
    sample_attempt: str = ""
    sample_id: str = ""
    query_id: str = ""
    stage_execution_id: str = ""
    session_id: str = ""
    context_session_ids: tuple[str, ...] = ()
    answer_session_ids: tuple[str, ...] = ()
    seed_key: str = ""
    correlation_id: str = ""
    metadata: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_environment(cls, **overrides: Any) -> "ModelCallContext":
        audit_sample = os.getenv("LME_AUDIT_SAMPLE", "").strip()
        sample_id, separator, sample_attempt = audit_sample.partition("/")
        values = {
            "run_id": os.getenv("RUN_ID", "").strip(),
            "sample_attempt": sample_attempt if separator else "",
            "sample_id": sample_id,
            **overrides,
        }
        return cls(**values)

    @classmethod
    def from_metric_metadata(
        cls,
        metadata: Mapping[str, object],
        **overrides: Any,
    ) -> "ModelCallContext":
        answer_sessions = _metadata_session_ids(metadata, "answer_session_ids")
        context_sessions = _metadata_session_ids(metadata, "context_session_ids")
        values = {
            "query_id": str(metadata.get("query_id", "")),
            "sample_id": str(metadata.get("query_id", "")),
            "context_session_ids": context_sessions,
            "answer_session_ids": answer_sessions,
            **overrides,
        }
        return cls.from_environment(**values)

    def with_correlation_id(self) -> "ModelCallContext":
        if self.correlation_id:
            return self
        return replace(self, correlation_id=uuid.uuid4().hex)

    @property
    def causal_session_is_answer_session(self) -> bool:
        return bool(
            self.session_id and self.session_id in self.answer_session_ids
        )

    @property
    def context_contains_answer_session(self) -> bool:
        return bool(
            set(self.context_session_ids).intersection(self.answer_session_ids)
        )

    @property
    def session_attribution(self) -> str:
        if self.session_id:
            return "exact"
        if self.context_session_ids:
            return "context_candidates"
        return "sample_only"

    def audit_fields(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "sample": self.sample_id,
            "sample_attempt": self.sample_attempt,
            "query_id": self.query_id,
            "stage_execution_id": self.stage_execution_id,
            "session": self.session_id,
            "context_session_ids": list(self.context_session_ids),
            "answer_session_ids": list(self.answer_session_ids),
            "seed_key": self.seed_key,
            "session_attribution": self.session_attribution,
            "causal_session_is_answer_session": (
                self.causal_session_is_answer_session
            ),
            "context_contains_answer_session": (
                self.context_contains_answer_session
            ),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CallPolicy:
    max_attempts: int
    deadline_seconds: float
    attempt_timeout_seconds: float
    empty_output_max_attempts: int = 2
    backoff_seconds: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)

    def __post_init__(self) -> None:
        for name in ("max_attempts", "empty_output_max_attempts"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be positive")
        for name in ("deadline_seconds", "attempt_timeout_seconds"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be positive")
        if not self.backoff_seconds or any(item < 0 for item in self.backoff_seconds):
            raise ValueError("backoff_seconds must be a non-empty non-negative tuple")

    def attempt_timeout(self, started_at: float) -> float:
        remaining = self.deadline_seconds - (time.monotonic() - started_at)
        if remaining <= 0:
            raise ModelCallError(
                FailureClass.TRANSIENT_UPSTREAM,
                "logical model call deadline exceeded",
                attempts=0,
            )
        return min(float(self.attempt_timeout_seconds), remaining)

    def backoff(self, attempt: int, rng: random.Random | None = None) -> float:
        index = min(max(0, attempt - 1), len(self.backoff_seconds) - 1)
        ceiling = self.backoff_seconds[index]
        if ceiling <= 0:
            return 0.0
        generator = rng or random.SystemRandom()
        return generator.uniform(0.0, ceiling)


class ModelCallError(RuntimeError):
    def __init__(
        self,
        failure_class: FailureClass,
        message: str,
        *,
        attempts: int = 0,
        status_code: int | None = None,
        provider_type: str = "",
        provider_code: str = "",
    ) -> None:
        super().__init__(message)
        self.failure_class = failure_class
        self.attempts = attempts
        self.status_code = status_code
        self.provider_type = provider_type
        self.provider_code = provider_code


class ContentPolicyRejected(ModelCallError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        super().__init__(FailureClass.CONTENT_POLICY_REJECTED, message, **kwargs)


class TransportFailure(RuntimeError):
    """A connection-level failure that can safely be retried by a business attempt."""


class HttpResponse:
    """HTTP response with optional pre-parsed JSON payload to avoid redundant encode/decode."""

    __slots__ = ("status_code", "headers", "_body", "_json_payload")

    def __init__(
        self,
        status_code: int,
        headers: Mapping[str, str],
        body: bytes | None = None,
        *,
        json_payload: dict[str, Any] | None = None,
    ) -> None:
        if body is None and json_payload is None:
            body = b""
        self.status_code = status_code
        self.headers = headers
        self._body = body
        self._json_payload = json_payload

    @property
    def body(self) -> bytes:
        if self._body is None:
            self._body = json.dumps(
                self._json_payload, separators=(",", ":")
            ).encode("utf-8")
        return self._body

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, HttpResponse):
            return NotImplemented
        return (
            self.status_code == other.status_code
            and self.headers == other.headers
            and self.body == other.body
        )

    def __repr__(self) -> str:
        return (
            f"HttpResponse(status_code={self.status_code!r}, "
            f"headers={self.headers!r}, body={self.body!r})"
        )

    def header(self, name: str, default: str = "") -> str:
        lowered = name.lower()
        for key, value in self.headers.items():
            if str(key).lower() == lowered:
                return str(value)
        return default

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> dict[str, Any]:
        if self._json_payload is not None:
            return self._json_payload
        try:
            value = json.loads(self.body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("response body is not valid JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("response body must be a JSON object")
        self._json_payload = value
        return value


class HttpxTransport:
    """One HTTP request per call. Connection reuse is handled by httpx internally."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        try:
            if self._client is None:
                response = httpx.post(url, headers=dict(headers), json=dict(payload), timeout=timeout)
            else:
                response = self._client.post(
                    url,
                    headers=dict(headers),
                    json=dict(payload),
                    timeout=timeout,
                )
        except httpx.HTTPError as exc:
            raise TransportFailure(f"{type(exc).__name__}: {exc}") from exc
        return HttpResponse(
            status_code=response.status_code,
            headers={str(key): str(value) for key, value in response.headers.items()},
            body=response.content,
        )


_QUOTA_MARKERS = ("budget_exceeded", "budget has been exceeded")
_CONTENT_POLICY_MARKERS = (
    "dashscopeexception",
    "系统检测到输入或生成内容可能包含不安全或敏感内容",
)
_AUDIT_LOCK = threading.Lock()
_CURRENT_CONTEXT: ContextVar[ModelCallContext | None] = ContextVar(
    "model_call_context",
    default=None,
)
_CONTENT_POLICY_BLOCKED: ContextVar[bool] = ContextVar(
    "model_call_content_policy_blocked",
    default=False,
)


@contextmanager
def bind_model_call_context(context: ModelCallContext) -> Iterator[None]:
    if not isinstance(context, ModelCallContext):
        raise TypeError("context must be a ModelCallContext")
    token = _CURRENT_CONTEXT.set(context)
    try:
        yield
    finally:
        _CURRENT_CONTEXT.reset(token)


def current_model_call_context() -> ModelCallContext:
    return _CURRENT_CONTEXT.get() or ModelCallContext.from_environment()


def reset_content_policy_block() -> None:
    _CONTENT_POLICY_BLOCKED.set(False)


def mark_content_policy_blocked() -> None:
    _CONTENT_POLICY_BLOCKED.set(True)


def content_policy_was_blocked() -> bool:
    return _CONTENT_POLICY_BLOCKED.get()


@contextmanager
def model_call_boundary(context: ModelCallContext) -> Iterator[None]:
    """Bind one business boundary and promote swallowed content-policy failures."""

    reset_content_policy_block()
    try:
        with bind_model_call_context(context):
            yield
        if content_policy_was_blocked():
            raise ContentPolicyRejected(
                "upstream content policy blocked the sample"
            )
    finally:
        reset_content_policy_block()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def gateway_response_fields(response: HttpResponse) -> dict[str, Any]:
    def number(name: str) -> float | None:
        raw = response.header(name, "").strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    return {
        "cache_status": response.header("X-Mem2-Cache-Status", "bypass"),
        "gateway_cache_action": response.header("X-Mem2-Cache-Action", "default"),
        "cache_key_sha256": response.header("X-Mem2-Cache-Key-Sha256"),
        "gateway_key_id": response.header("X-Mem2-Key-Id"),
        "gateway_key_state": response.header("X-Mem2-Key-State"),
        "gateway_scheduler_reason": response.header("X-Mem2-Scheduler-Reason"),
        "gateway_admission_wait_ms": number("X-Mem2-Admission-Wait-Ms"),
        "gateway_upstream_elapsed_ms": number("X-Mem2-Upstream-Elapsed-Ms"),
    }


def is_quota_exceeded(status_code: int, body: str) -> bool:
    lowered = body.lower()
    return status_code == 429 and any(marker in lowered for marker in _QUOTA_MARKERS)


def is_content_policy_rejected(status_code: int, body: str) -> bool:
    lowered = body.lower()
    escaped_chinese_marker = (
        "\\u7cfb\\u7edf\\u68c0\\u6d4b\\u5230\\u8f93\\u5165"
    )
    return status_code == 400 and (
        all(marker in lowered for marker in _CONTENT_POLICY_MARKERS)
        or (
            "dashscopeexception" in lowered
            and escaped_chinese_marker in lowered
        )
    )


def classify_http_failure(status_code: int, body: str) -> FailureClass:
    if is_quota_exceeded(status_code, body):
        return FailureClass.QUOTA_EXCEEDED
    if status_code == 429:
        return FailureClass.RATE_LIMITED
    if status_code in {401, 403}:
        return FailureClass.AUTH_FAILED
    if is_content_policy_rejected(status_code, body):
        return FailureClass.CONTENT_POLICY_REJECTED
    if status_code in {408, 425} or 500 <= status_code <= 599:
        lowered = body.lower()
        if status_code == 503 and (
            "pool_unavailable" in lowered or "no active upstream key" in lowered
        ):
            return FailureClass.POOL_UNAVAILABLE
        return FailureClass.TRANSIENT_UPSTREAM
    if 400 <= status_code <= 499:
        return FailureClass.INVALID_REQUEST
    return FailureClass.INVALID_REQUEST


def failure_is_immediate(failure_class: FailureClass) -> bool:
    return failure_class in {
        FailureClass.RATE_LIMITED,
        FailureClass.QUOTA_EXCEEDED,
        FailureClass.AUTH_FAILED,
    }


def error_fields(payload: Mapping[str, Any], raw_text: str) -> tuple[str, str, str]:
    error = payload.get("error")
    if not isinstance(error, Mapping):
        error = payload
    provider_type = str(error.get("type", "") or "")
    provider_code = str(error.get("code", "") or "")
    message = str(error.get("message", "") or raw_text)
    return provider_type, provider_code, message


_request_audit_path: ContextVar[Path | None] = ContextVar("request_audit_path", default=None)


@contextmanager
def model_audit_destination(path: Path):
    token = _request_audit_path.set(path)
    try:
        yield
    finally:
        _request_audit_path.reset(token)


def audit_path() -> Path | None:
    if (path := _request_audit_path.get()) is not None:
        return path
    raw = os.getenv("LME_CLIENT_API_AUDIT_PATH", "").strip()
    return Path(raw) if raw else None


_MAX_AUDIT_HANDLES = 32
_AUDIT_HANDLES: OrderedDict[Path, tuple[tuple[int, int], TextIO]] = OrderedDict()


def _path_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def close_audit_handles() -> None:
    with _AUDIT_LOCK:
        for _, handle in _AUDIT_HANDLES.values():
            try:
                handle.close()
            except OSError:
                pass
        _AUDIT_HANDLES.clear()


atexit.register(close_audit_handles)


def _get_audit_handle(destination: Path) -> TextIO:
    resolved = destination.resolve()
    cached = _AUDIT_HANDLES.get(resolved)
    if cached is not None:
        cached_id, handle = cached
        if not handle.closed and _path_identity(resolved) == cached_id:
            _AUDIT_HANDLES.move_to_end(resolved)
            return handle
        _AUDIT_HANDLES.pop(resolved, None)
        try:
            handle.close()
        except OSError:
            pass
    resolved.parent.mkdir(parents=True, exist_ok=True)
    handle = resolved.open("a", encoding="utf-8")
    st = os.fstat(handle.fileno())
    _AUDIT_HANDLES[resolved] = ((st.st_dev, st.st_ino), handle)
    while len(_AUDIT_HANDLES) > _MAX_AUDIT_HANDLES:
        _, (_, evicted) = _AUDIT_HANDLES.popitem(last=False)
        try:
            evicted.close()
        except OSError:
            pass
    return handle


def append_audit(row: Mapping[str, Any], path: Path | None = None) -> None:
    destination = path or audit_path()
    if destination is None:
        return
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **dict(row),
    }
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _AUDIT_LOCK:
        handle = _get_audit_handle(destination)
        handle.write(line)
        handle.flush()


def record_protocol_failure(
    *,
    stage: str,
    context: ModelCallContext,
    input_hash: str,
    output: str,
    reason: str,
    audit_file: Path | None = None,
) -> None:
    append_audit(
        {
            "event": "protocol_failure",
            "status": "parse_failure",
            "failure_class": FailureClass.PARSE_FAILURE.value,
            "category": stage,
            "stage": stage,
            "correlation_id": context.correlation_id,
            **context.audit_fields(),
            "input_sha256": input_hash,
            "output_sha256": sha256_text(output),
            "output_chars": len(output),
            "reason": reason,
        },
        audit_file,
    )


def record_content_policy_incident(
    *,
    stage: str,
    context: ModelCallContext,
    input_hash: str,
    status_code: int,
    marker_hash: str,
    audit_file: Path | None = None,
) -> None:
    attribution = (
        "exact"
        if stage == "extract" and context.session_id
        else (
            "context_candidates"
            if context.context_session_ids
            else "sample_only"
        )
    )
    causal_session = context.session_id if attribution == "exact" else "unknown"
    row = {
        "event": "content_policy_rejected",
        "category": stage,
        "stage": stage,
        "correlation_id": context.correlation_id,
        **context.audit_fields(),
        "input_sha256": input_hash,
        "status_code": status_code,
        "marker_sha256": marker_hash,
        "causal_session": causal_session,
        "session_attribution": attribution,
        "causal_session_is_answer_session": (
            context.causal_session_is_answer_session
            if attribution == "exact"
            else False
        ),
        "question_type": context.metadata.get("question_type", ""),
    }
    append_audit(row, audit_file)
    raw_path = os.getenv("LME_CONTENT_POLICY_INCIDENTS_PATH", "").strip()
    if raw_path:
        append_audit(row, Path(raw_path))
