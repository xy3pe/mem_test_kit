"""Shared model-call context, HTTP transport, boundary propagation, and audit helpers."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import threading
import uuid
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

import httpx

from mem_eval.model_access.retry_policy import (
    CallPolicy,
    ContentPolicyRejected,
    FailureClass,
    ModelCallError,
    ProviderErrorInfo,
    TransportFailure,
    classify_http_failure,
    error_fields,
    failure_is_immediate,
    is_content_policy_rejected,
    is_quota_exceeded,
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
_REQUEST_AUDIT_PATH: ContextVar[Path | None] = ContextVar("request_audit_path", default=None)
_MAX_AUDIT_HANDLES = 32
_AUDIT_HANDLES: OrderedDict[Path, tuple[tuple[int, int], TextIO]] = OrderedDict()


def _metadata_session_ids(metadata: Mapping[str, object], name: str) -> tuple[str, ...]:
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


@dataclass(frozen=True)
class ModelCallContext:
    """Correlation and attribution metadata bound around a logical model call."""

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
    def from_environment(cls, **overrides: Any) -> ModelCallContext:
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
    ) -> ModelCallContext:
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

    def with_correlation_id(self) -> ModelCallContext:
        if self.correlation_id:
            return self
        return replace(self, correlation_id=uuid.uuid4().hex)

    @property
    def causal_session_is_answer_session(self) -> bool:
        return bool(self.session_id and self.session_id in self.answer_session_ids)

    @property
    def context_contains_answer_session(self) -> bool:
        return bool(set(self.context_session_ids).intersection(self.answer_session_ids))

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
            "causal_session_is_answer_session": self.causal_session_is_answer_session,
            "context_contains_answer_session": self.context_contains_answer_session,
            "metadata": dict(self.metadata),
        }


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
            self._body = json.dumps(self._json_payload, separators=(",", ":")).encode("utf-8")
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
                response = httpx.post(
                    url,
                    headers=dict(headers),
                    json=dict(payload),
                    timeout=timeout,
                )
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
            raise ContentPolicyRejected("upstream content policy blocked the sample")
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
        "cache_status": response.header("X-MemEval-Cache-Status", "bypass"),
        "gateway_cache_action": response.header("X-MemEval-Cache-Action", "default"),
        "cache_key_sha256": response.header("X-MemEval-Cache-Key-Sha256"),
        "gateway_key_id": response.header("X-MemEval-Key-Id"),
        "gateway_key_state": response.header("X-MemEval-Key-State"),
        "gateway_scheduler_reason": response.header("X-MemEval-Scheduler-Reason"),
        "gateway_admission_wait_ms": number("X-MemEval-Admission-Wait-Ms"),
        "gateway_upstream_elapsed_ms": number("X-MemEval-Upstream-Elapsed-Ms"),
    }


@contextmanager
def model_audit_destination(path: Path) -> Iterator[None]:
    token = _REQUEST_AUDIT_PATH.set(path)
    try:
        yield
    finally:
        _REQUEST_AUDIT_PATH.reset(token)


def audit_path() -> Path | None:
    path = _REQUEST_AUDIT_PATH.get()
    if path is not None:
        return path
    raw = os.getenv("LME_CLIENT_API_AUDIT_PATH", "").strip()
    return Path(raw) if raw else None


def _path_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def close_audit_handles() -> None:
    with _AUDIT_LOCK:
        for _, handle in _AUDIT_HANDLES.values():
            with suppress(OSError):
                handle.close()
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
        with suppress(OSError):
            handle.close()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    handle = resolved.open("a", encoding="utf-8")
    st = os.fstat(handle.fileno())
    _AUDIT_HANDLES[resolved] = ((st.st_dev, st.st_ino), handle)
    while len(_AUDIT_HANDLES) > _MAX_AUDIT_HANDLES:
        _, (_, evicted) = _AUDIT_HANDLES.popitem(last=False)
        with suppress(OSError):
            evicted.close()
    return handle


def append_audit(row: Mapping[str, Any], path: Path | None = None) -> None:
    destination = path or audit_path()
    if destination is None:
        return
    payload = {
        "timestamp": datetime.now(UTC).isoformat(),
        **dict(row),
    }
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _AUDIT_LOCK:
        handle = _get_audit_handle(destination)
        handle.write(line)
        handle.flush()


@dataclass(frozen=True)
class ProtocolFailureEvent:
    """Typed record for a protocol or response-parse failure audit row."""

    stage: str
    context: ModelCallContext
    input_hash: str
    output: str
    reason: str
    audit_file: Path | None = None


def record_protocol_failure(event: ProtocolFailureEvent) -> None:
    append_audit(
        {
            "event": "protocol_failure",
            "status": "parse_failure",
            "failure_class": FailureClass.PARSE_FAILURE.value,
            "category": event.stage,
            "stage": event.stage,
            "correlation_id": event.context.correlation_id,
            **event.context.audit_fields(),
            "input_sha256": event.input_hash,
            "output_sha256": sha256_text(event.output),
            "output_chars": len(event.output),
            "reason": event.reason,
        },
        event.audit_file,
    )


@dataclass(frozen=True)
class ContentPolicyIncidentEvent:
    """Typed record for an upstream content-policy rejection audit row."""

    stage: str
    context: ModelCallContext
    input_hash: str
    status_code: int
    marker_hash: str
    audit_file: Path | None = None


def record_content_policy_incident(event: ContentPolicyIncidentEvent) -> None:
    context = event.context
    attribution = (
        "exact"
        if event.stage == "extract" and context.session_id
        else ("context_candidates" if context.context_session_ids else "sample_only")
    )
    causal_session = context.session_id if attribution == "exact" else "unknown"
    row = {
        "event": "content_policy_rejected",
        "category": event.stage,
        "stage": event.stage,
        "correlation_id": context.correlation_id,
        **context.audit_fields(),
        "input_sha256": event.input_hash,
        "status_code": event.status_code,
        "marker_sha256": event.marker_hash,
        "causal_session": causal_session,
        "session_attribution": attribution,
        "causal_session_is_answer_session": (
            context.causal_session_is_answer_session if attribution == "exact" else False
        ),
        "question_type": context.metadata.get("question_type", ""),
    }
    append_audit(row, event.audit_file)
    raw_path = os.getenv("LME_CONTENT_POLICY_INCIDENTS_PATH", "").strip()
    if raw_path:
        append_audit(row, Path(raw_path))


__all__ = [
    "CallPolicy",
    "ContentPolicyIncidentEvent",
    "ContentPolicyRejected",
    "FailureClass",
    "HttpResponse",
    "HttpxTransport",
    "ModelCallContext",
    "ModelCallError",
    "ProtocolFailureEvent",
    "ProviderErrorInfo",
    "TransportFailure",
    "append_audit",
    "audit_path",
    "bind_model_call_context",
    "classify_http_failure",
    "close_audit_handles",
    "content_policy_was_blocked",
    "current_model_call_context",
    "error_fields",
    "failure_is_immediate",
    "gateway_response_fields",
    "is_content_policy_rejected",
    "is_quota_exceeded",
    "mark_content_policy_blocked",
    "model_audit_destination",
    "model_call_boundary",
    "record_content_policy_incident",
    "record_protocol_failure",
    "reset_content_policy_block",
    "sha256_text",
]
