"""Unified domain exception hierarchy, retry classification, and CLI exit codes."""

from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    """Standard CLI exit codes per docs/architecture/coding-standards.md."""

    OK = 0
    RUNTIME_ERROR = 1
    CONFIG_ERROR = 2
    TIME_BOXED = 3
    LOCK_CONFLICT = 4
    SIGINT = 130
    SIGTERM = 143


class MemEvalError(Exception):
    """Base domain error for Mem2 Evaluation Kit."""

    retryable: bool = False
    exit_code: int = int(ExitCode.RUNTIME_ERROR)


class ContractError(MemEvalError):
    """Fail-closed contract, schema, or fingerprint verification failure."""

    retryable = False
    exit_code = int(ExitCode.CONFIG_ERROR)


class ConfigError(MemEvalError):
    """Fail-closed configuration or CLI argument validation failure."""

    retryable = False
    exit_code = int(ExitCode.CONFIG_ERROR)


class SourceError(MemEvalError):
    """Fail-closed dataset or source checkout validation failure."""

    retryable = False
    exit_code = int(ExitCode.CONFIG_ERROR)


class LockConflictError(MemEvalError):
    """Fail-closed lock contention or concurrency quota rejection."""

    retryable = False
    exit_code = int(ExitCode.LOCK_CONFLICT)


class AuthError(MemEvalError):
    """Fail-closed upstream authentication or authorization failure (401/403)."""

    retryable = False
    exit_code = int(ExitCode.RUNTIME_ERROR)


class GatewayError(MemEvalError):
    """Upstream or gateway transport error; retryability depends on subclass."""

    retryable = True
    exit_code = int(ExitCode.RUNTIME_ERROR)

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RateLimitError(GatewayError):
    """Retryable upstream rate limit (HTTP 429) error."""

    retryable = True


class TransientUpstreamError(GatewayError):
    """Retryable upstream 5xx, timeout, or connection reset error."""

    retryable = True


def is_retryable(exc: BaseException) -> bool:
    """Return True when ``exc`` falls within the business retry boundary."""
    if isinstance(exc, MemEvalError):
        return exc.retryable
    return isinstance(exc, (TimeoutError, ConnectionError))
