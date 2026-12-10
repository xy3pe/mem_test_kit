"""Failure taxonomy, retry/backoff policy, and HTTP error classification."""

from __future__ import annotations

import random
import time
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

_QUOTA_MARKERS = ("budget_exceeded", "budget has been exceeded")
_CONTENT_POLICY_MARKERS = (
    "dashscopeexception",
    "系统检测到输入或生成内容可能包含不安全或敏感内容",
)


class FailureClass(str, Enum):
    """Canonical business-layer model call failure categories."""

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
class ProviderErrorInfo:
    """Upstream provider error identifiers extracted from HTTP error bodies."""

    provider_type: str = ""
    provider_code: str = ""


class ModelCallError(RuntimeError):
    """Structured business-layer error raised by LLM and embedding calls."""

    def __init__(
        self,
        failure_class: FailureClass,
        message: str,
        *,
        attempts: int = 0,
        status_code: int | None = None,
        provider_error: ProviderErrorInfo | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_class = failure_class
        self.attempts = attempts
        self.status_code = status_code
        info = provider_error or ProviderErrorInfo()
        self.provider_type = info.provider_type
        self.provider_code = info.provider_code


class ContentPolicyRejected(ModelCallError):
    """Fail-closed error indicating upstream content-safety rejection."""

    def __init__(
        self,
        message: str,
        *,
        attempts: int = 0,
        status_code: int | None = None,
        provider_error: ProviderErrorInfo | None = None,
    ) -> None:
        super().__init__(
            FailureClass.CONTENT_POLICY_REJECTED,
            message,
            attempts=attempts,
            status_code=status_code,
            provider_error=provider_error,
        )


class TransportFailure(RuntimeError):
    """A connection-level failure that can safely be retried by a business attempt."""


@dataclass(frozen=True)
class CallPolicy:
    """Bounded business-layer retry, deadline, timeout, and backoff policy."""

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
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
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


def is_quota_exceeded(status_code: int, body: str) -> bool:
    lowered = body.lower()
    return status_code == 429 and any(marker in lowered for marker in _QUOTA_MARKERS)


def is_content_policy_rejected(status_code: int, body: str) -> bool:
    lowered = body.lower()
    escaped_chinese_marker = "\\u7cfb\\u7edf\\u68c0\\u6d4b\\u5230\\u8f93\\u5165"
    return status_code == 400 and (
        all(marker in lowered for marker in _CONTENT_POLICY_MARKERS)
        or ("dashscopeexception" in lowered and escaped_chinese_marker in lowered)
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


__all__ = [
    "CallPolicy",
    "ContentPolicyRejected",
    "FailureClass",
    "ModelCallError",
    "ProviderErrorInfo",
    "TransportFailure",
    "classify_http_failure",
    "error_fields",
    "failure_is_immediate",
    "is_content_policy_rejected",
    "is_quota_exceeded",
]
