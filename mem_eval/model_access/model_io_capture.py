"""Bounded business-side capture of complete LLM request/response diagnostics."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.model_access.common_call import (
    HttpResponse,
    ModelCallContext,
    gateway_response_fields,
    sha256_text,
)
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import LLMStage, parse_stage

_CAPTURE_LOCK = threading.Lock()
_CAPTURE_COUNTS: dict[tuple[Path, LLMStage], int] = {}


def _boolean(value: str, *, name: str) -> bool:
    lowered = value.strip().lower()
    if lowered in {"true", "1", "yes", "on"}:
        return True
    if lowered in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _positive_int(value: str, *, name: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _canonical_json_sha256(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_text(encoded)


def request_component_hashes(request: LLMRequest) -> dict[str, str]:
    payload = request.canonical_payload()
    raw_messages = payload.get("messages")
    messages = raw_messages if isinstance(raw_messages, list) else []
    system_messages = [
        item for item in messages if isinstance(item, Mapping) and item.get("role") == "system"
    ]
    user_messages = [
        item for item in messages if isinstance(item, Mapping) and item.get("role") != "system"
    ]
    semantics = {key: value for key, value in payload.items() if key != "messages"}
    return {
        "input_sha256": request.sha256(),
        "system_context_sha256": _canonical_json_sha256(system_messages),
        "user_input_sha256": _canonical_json_sha256(user_messages),
        "request_semantics_sha256": _canonical_json_sha256(semantics),
    }


@dataclass(frozen=True)
class ModelIOCapturePolicy:
    """Bounded stage-filtered capture policy loaded from runtime environment."""

    enabled: bool
    stages: frozenset[LLMStage]
    max_cases_per_stage: int
    max_case_bytes: int

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")
        if not isinstance(self.stages, frozenset):
            raise ValueError("stages must be a frozenset")
        for stage in self.stages:
            if not isinstance(stage, LLMStage):
                raise ValueError("stages must contain LLMStage values")
        for name in ("max_cases_per_stage", "max_case_bytes"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")

    @classmethod
    def from_environment(cls) -> ModelIOCapturePolicy:
        enabled = _boolean(
            os.getenv("MODEL_IO_CAPTURE_ENABLED", "false"),
            name="MODEL_IO_CAPTURE_ENABLED",
        )
        raw_stages = os.getenv("MODEL_IO_CAPTURE_STAGES", "dedup.batch,dedup.single")
        stages = frozenset(
            parse_stage(item.strip()) for item in raw_stages.split(",") if item.strip()
        )
        if not stages:
            raise ValueError("MODEL_IO_CAPTURE_STAGES must not be empty")
        return cls(
            enabled=enabled,
            stages=stages,
            max_cases_per_stage=_positive_int(
                os.getenv("MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE", "32"),
                name="MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE",
            ),
            max_case_bytes=_positive_int(
                os.getenv("MODEL_IO_CAPTURE_MAX_CASE_BYTES", "262144"),
                name="MODEL_IO_CAPTURE_MAX_CASE_BYTES",
            ),
        )


@dataclass(frozen=True)
class CaptureEvent:
    """Typed payload describing one completed LLM attempt for IO capture."""

    stage: LLMStage
    request: LLMRequest
    response: HttpResponse
    assistant_content: str
    usage: Mapping[str, Any]
    finish_reason: str
    protocol_issue: str
    context: ModelCallContext
    logical_request_id: str
    business_attempt_id: str
    elapsed_ms: float


class ModelIOCapture:
    """Append-only diagnostic writer for bounded full LLM request/response samples."""

    def __init__(self, policy: ModelIOCapturePolicy, audit_file: Path | None) -> None:
        self.policy = policy
        self.path = (
            audit_file.parent / "diagnostics" / "model_io_capture.jsonl"
            if audit_file is not None
            else Path()
        )

    def capture(self, event: CaptureEvent) -> str:
        if not self.policy.enabled or event.stage not in self.policy.stages:
            return "not_selected"
        if not self.path.is_absolute() or self.path.name == "":
            return "write_error"

        request_payload = event.request.canonical_payload()
        request_bytes = json.dumps(
            request_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(request_bytes) + len(event.response.body) > self.policy.max_case_bytes:
            return "too_large"

        key = (self.path, event.stage)
        try:
            with _CAPTURE_LOCK:
                count = _CAPTURE_COUNTS.get(key)
                if count is None:
                    count = self._existing_case_count(event.stage)
                if count >= self.policy.max_cases_per_stage:
                    _CAPTURE_COUNTS[key] = count
                    return "limit_reached"
                sequence = count + 1
                row = self._build_row(event, request_payload, sequence)
                self._append(row)
                _CAPTURE_COUNTS[key] = sequence
                return "captured"
        except (OSError, TypeError, ValueError):
            return "write_error"

    @staticmethod
    def _build_row(
        event: CaptureEvent,
        request_payload: Mapping[str, Any],
        sequence: int,
    ) -> dict[str, Any]:
        hashes = request_component_hashes(event.request)
        gateway = gateway_response_fields(event.response)
        context = event.context
        return {
            "schema_version": 1,
            "event": "model_io_capture",
            "captured_at": datetime.now(UTC).isoformat(),
            "capture_seq": sequence,
            "run_id": context.run_id,
            "sample": context.sample_id,
            "sample_attempt": context.sample_attempt,
            "stage_execution_id": context.stage_execution_id,
            "session": context.session_id,
            "context_session_ids": list(context.context_session_ids),
            "answer_session_ids": list(context.answer_session_ids),
            "session_attribution": context.session_attribution,
            "seed_key": context.seed_key,
            "logical_request_id": event.logical_request_id,
            "business_attempt_id": event.business_attempt_id,
            "correlation_sha256": sha256_text(event.logical_request_id),
            "stage": event.stage.value,
            "request": dict(request_payload),
            "request_sha256": hashes["input_sha256"],
            "system_context_sha256": hashes["system_context_sha256"],
            "user_input_sha256": hashes["user_input_sha256"],
            "request_semantics_sha256": hashes["request_semantics_sha256"],
            "http_status": event.response.status_code,
            "response_body": event.response.text,
            "response_body_sha256": hashlib.sha256(event.response.body).hexdigest(),
            "assistant_content": event.assistant_content,
            "output_sha256": sha256_text(event.assistant_content),
            "usage": dict(event.usage),
            "finish_reason": event.finish_reason,
            "protocol_issue": event.protocol_issue,
            "gateway": {
                "cache_status": gateway["cache_status"],
                "key_id": gateway["gateway_key_id"],
                "key_state": gateway["gateway_key_state"],
                "scheduler_reason": gateway["gateway_scheduler_reason"],
                "admission_wait_ms": gateway["gateway_admission_wait_ms"],
                "upstream_elapsed_ms": gateway["gateway_upstream_elapsed_ms"],
            },
            "elapsed_ms": event.elapsed_ms,
        }

    def _existing_case_count(self, stage: LLMStage) -> int:
        if not self.path.is_file():
            return 0
        count = 0
        with self.path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("event") == "model_io_capture" and row.get("stage") == stage.value:
                    count += 1
        return count

    def _append(self, row: Mapping[str, Any]) -> None:
        encoded = json.dumps(row, ensure_ascii=False) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        descriptor = os.open(
            self.path,
            os.O_APPEND | os.O_CREAT | os.O_WRONLY,
            0o600,
        )
        try:
            os.chmod(self.path, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                descriptor = -1
                handle.write(encoded)
        finally:
            if descriptor >= 0:
                os.close(descriptor)


__all__ = [
    "CaptureEvent",
    "ModelIOCapture",
    "ModelIOCapturePolicy",
    "request_component_hashes",
]
