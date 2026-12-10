"""Shared dependency-free foundation utilities, settings, errors, and port protocols."""

from __future__ import annotations

from mem_eval.common.atomic_io import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    file_lock,
)
from mem_eval.common.errors import (
    AuthError,
    ConfigError,
    ContractError,
    ExitCode,
    GatewayError,
    LockConflictError,
    MemEvalError,
    RateLimitError,
    SourceError,
    TransientUpstreamError,
    is_retryable,
)
from mem_eval.common.hashing import (
    canonical_json_bytes,
    canonical_sha256,
    resolve_llm_cache_namespace,
    sha256_bytes,
    sha256_file,
)
from mem_eval.common.logging_utils import (
    SecretRedactingFilter,
    configure_logging,
    redact_secrets,
)
from mem_eval.common.repo_url import (
    normalize_repo_url,
    short_repo_label,
    validate_http_url,
)
from mem_eval.common.timefmt import (
    SHANGHAI_TZ,
    format_duration,
    format_shanghai,
    now_iso,
    now_shanghai,
)

__all__ = [
    "SHANGHAI_TZ",
    "AuthError",
    "ConfigError",
    "ContractError",
    "ExitCode",
    "GatewayError",
    "LockConflictError",
    "MemEvalError",
    "RateLimitError",
    "SecretRedactingFilter",
    "SourceError",
    "TransientUpstreamError",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "canonical_json_bytes",
    "canonical_sha256",
    "configure_logging",
    "file_lock",
    "format_duration",
    "format_shanghai",
    "is_retryable",
    "normalize_repo_url",
    "now_iso",
    "now_shanghai",
    "redact_secrets",
    "resolve_llm_cache_namespace",
    "sha256_bytes",
    "sha256_file",
    "short_repo_label",
    "validate_http_url",
]
