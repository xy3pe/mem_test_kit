"""Structured attempt audit builders for LLM and embedding model calls."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.model_access.common_call import (
    HttpResponse,
    ModelCallContext,
    ModelCallError,
    append_audit,
    gateway_response_fields,
    sha256_text,
)
from mem_eval.model_access.embedding_request import EmbeddingRequest
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import LLMStage
from mem_eval.model_access.model_io_capture import request_component_hashes

_EMPTY_GATEWAY_FIELDS: dict[str, Any] = {
    "cache_status": "bypass",
    "gateway_cache_action": "default",
    "cache_key_sha256": "",
    "gateway_key_id": "",
    "gateway_key_state": "",
    "gateway_scheduler_reason": "",
    "gateway_admission_wait_ms": None,
    "gateway_upstream_elapsed_ms": None,
}


@dataclass(frozen=True)
class LLMAttemptMeta:
    """Shared identity fields for one LLM business attempt."""

    stage: LLMStage
    context: ModelCallContext
    request: LLMRequest
    input_hash: str
    component_hashes: Mapping[str, str]
    logical_request_id: str
    business_attempt_id: str
    attempt: int
    audit_file: Path | None = None


@dataclass(frozen=True)
class LLMSuccessAudit:
    """Outcome fields for a succeeded LLM business attempt."""

    content: str
    usage: Mapping[str, Any]
    finish_reason: str
    protocol_issue_value: str
    gateway_fields: Mapping[str, Any]
    io_capture_status: str
    elapsed_ms: float
    response: HttpResponse


def write_llm_success_audit(meta: LLMAttemptMeta, outcome: LLMSuccessAudit) -> None:
    append_audit(
        {
            "event": "model_call_attempt",
            "category": meta.stage.value,
            "stage": meta.stage.value,
            "status": "success",
            "attempt": meta.attempt,
            "model": meta.request.model,
            "reasoning_effort": meta.request.reasoning_effort,
            "max_tokens": meta.request.max_tokens,
            "logical_request_id": meta.logical_request_id,
            "business_attempt_id": meta.business_attempt_id,
            "correlation_id": meta.context.correlation_id,
            "correlation_sha256": sha256_text(meta.logical_request_id),
            **meta.context.audit_fields(),
            "input_sha256": meta.input_hash,
            "system_context_sha256": meta.component_hashes["system_context_sha256"],
            "user_input_sha256": meta.component_hashes["user_input_sha256"],
            "request_semantics_sha256": meta.component_hashes["request_semantics_sha256"],
            "output_sha256": sha256_text(outcome.content),
            "response_body_sha256": hashlib.sha256(outcome.response.body).hexdigest(),
            "output_chars": len(outcome.content),
            "empty_response": False,
            "usage": dict(outcome.usage),
            "finish_reason": outcome.finish_reason,
            "protocol_issue": outcome.protocol_issue_value,
            "io_capture_status": outcome.io_capture_status,
            "http_status": outcome.response.status_code,
            **dict(outcome.gateway_fields),
            "elapsed_ms": outcome.elapsed_ms,
        },
        meta.audit_file,
    )


def write_llm_error_audit(
    meta: LLMAttemptMeta,
    failure: ModelCallError,
    started_at: float,
    *,
    response: HttpResponse | None = None,
    protocol_issue_value: str = "",
) -> None:
    body = response.text if response is not None else ""
    component_hashes = meta.component_hashes or request_component_hashes(meta.request)
    gateway_fields = (
        gateway_response_fields(response) if response is not None else dict(_EMPTY_GATEWAY_FIELDS)
    )
    append_audit(
        {
            "event": "model_call_attempt",
            "category": meta.stage.value,
            "stage": meta.stage.value,
            "status": "error",
            "failure_class": failure.failure_class.value,
            "attempt": meta.attempt,
            "model": meta.request.model,
            "reasoning_effort": meta.request.reasoning_effort,
            "max_tokens": meta.request.max_tokens,
            "logical_request_id": meta.logical_request_id,
            "business_attempt_id": meta.business_attempt_id,
            "correlation_id": meta.context.correlation_id,
            "correlation_sha256": sha256_text(meta.logical_request_id),
            **meta.context.audit_fields(),
            "input_sha256": meta.input_hash,
            "system_context_sha256": component_hashes["system_context_sha256"],
            "user_input_sha256": component_hashes["user_input_sha256"],
            "request_semantics_sha256": component_hashes["request_semantics_sha256"],
            "response_body_sha256": (
                hashlib.sha256(response.body).hexdigest() if response is not None else ""
            ),
            "response_chars": len(body),
            "protocol_issue": protocol_issue_value,
            "http_status": failure.status_code,
            **dict(gateway_fields),
            "provider_type": failure.provider_type,
            "provider_code": failure.provider_code,
            "elapsed_ms": (time.monotonic() - started_at) * 1000.0,
        },
        meta.audit_file,
    )


@dataclass(frozen=True)
class EmbeddingAttemptMeta:
    """Shared identity fields for one embedding business attempt."""

    context: ModelCallContext
    request: EmbeddingRequest
    input_hash: str
    logical_request_id: str
    business_attempt_id: str
    attempt: int
    audit_file: Path | None = None


def write_embedding_success_audit(
    meta: EmbeddingAttemptMeta,
    vectors: list[list[float]],
    usage: Mapping[str, Any],
    started_at: float,
    gateway_fields: Mapping[str, Any],
) -> None:
    append_audit(
        {
            "event": "model_call_attempt",
            "category": "embedding",
            "stage": "embedding",
            "status": "success",
            "attempt": meta.attempt,
            "model": meta.request.model,
            "logical_request_id": meta.logical_request_id,
            "business_attempt_id": meta.business_attempt_id,
            "correlation_id": meta.context.correlation_id,
            "correlation_sha256": sha256_text(meta.logical_request_id),
            **meta.context.audit_fields(),
            "input_sha256": meta.input_hash,
            "input_count": len(meta.request.inputs),
            "output_count": len(vectors),
            "dimension": len(vectors[0]) if vectors else 0,
            "usage": dict(usage),
            **dict(gateway_fields),
            "elapsed_ms": (time.monotonic() - started_at) * 1000.0,
        },
        meta.audit_file,
    )


def write_embedding_error_audit(
    meta: EmbeddingAttemptMeta,
    failure: ModelCallError,
    started_at: float,
    *,
    response: HttpResponse | None = None,
) -> None:
    gateway_fields = (
        gateway_response_fields(response)
        if response is not None
        else {
            "cache_status": "bypass",
            "gateway_key_id": "",
            "gateway_key_state": "",
            "gateway_scheduler_reason": "",
            "gateway_admission_wait_ms": None,
            "gateway_upstream_elapsed_ms": None,
        }
    )
    append_audit(
        {
            "event": "model_call_attempt",
            "category": "embedding",
            "stage": "embedding",
            "status": "error",
            "failure_class": failure.failure_class.value,
            "attempt": meta.attempt,
            "model": meta.request.model,
            "logical_request_id": meta.logical_request_id,
            "business_attempt_id": meta.business_attempt_id,
            "correlation_id": meta.context.correlation_id,
            "correlation_sha256": sha256_text(meta.logical_request_id),
            **meta.context.audit_fields(),
            "input_sha256": meta.input_hash,
            "input_count": len(meta.request.inputs),
            "response_body_sha256": (
                hashlib.sha256(response.body).hexdigest() if response is not None else ""
            ),
            "http_status": failure.status_code,
            **dict(gateway_fields),
            "provider_type": failure.provider_type,
            "provider_code": failure.provider_code,
            "elapsed_ms": (time.monotonic() - started_at) * 1000.0,
        },
        meta.audit_file,
    )


__all__ = [
    "EmbeddingAttemptMeta",
    "LLMAttemptMeta",
    "LLMSuccessAudit",
    "write_embedding_error_audit",
    "write_embedding_success_audit",
    "write_llm_error_audit",
    "write_llm_success_audit",
]
