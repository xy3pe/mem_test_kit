"""Audit parsing, structural ID normalization, and capture validation for dedup analysis."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.hashing import canonical_sha256, sha256_bytes
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import LLMStage, protocol_issue
from mem_eval.model_access.model_io_capture import request_component_hashes

DEDUP_STAGES = frozenset({LLMStage.DEDUP_BATCH, LLMStage.DEDUP_SINGLE})
_CANDIDATE_ID = re.compile(r"(?m)^\[([^\]\r\n]+)\](?=:)")
_EXISTING_ID = re.compile(r"(?m)^[ \t]+e\|([^|\r\n]+)(?=\|)")
_SINGLE_MEMORY_ID = re.compile(r"(?m)^\[Memory ID:\s*([^\]\r\n]+)\]\s*$")
_KNOWN_REQUEST_KEYS = frozenset(
    {"model", "messages", "reasoning_effort", "temperature", "max_tokens"}
)


@dataclass(frozen=True)
class AuditAttempt:
    """Normalized dedup LLM call attempt extracted from ``api_audit.jsonl``."""

    run_id: str
    stage: LLMStage
    audit_path: Path
    input_sha256: str
    system_context_sha256: str
    user_input_sha256: str
    request_semantics_sha256: str
    business_attempt_id: str
    logical_request_id: str
    status: str
    http_status: int | None
    protocol_issue: str
    response_body_sha256: str
    output_sha256: str

    @property
    def cacheable(self) -> bool:
        if self.status != "success" or self.http_status is None:
            return False
        if not 200 <= self.http_status < 300:
            return False
        return not self.protocol_issue and bool(self.output_sha256)


def int_or_none(value: object) -> int | None:
    """Return ``value`` if it is a plain int (excluding bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def text_or_empty(value: object) -> str:
    """Return ``value`` when it is a ``str``, else ``""``."""
    return value if isinstance(value, str) else ""


def read_jsonl(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read a JSONL file into object rows plus count of malformed lines."""
    rows: list[dict[str, Any]] = []
    malformed = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if isinstance(row, dict):
                rows.append(row)
            else:
                malformed += 1
    return rows, malformed


def load_audits(
    run_dir: Path,
) -> tuple[list[AuditAttempt], dict[Path, list[AuditAttempt]], int, int]:
    """Load dedup-stage audit attempts from all sample attempts under ``run_dir``."""
    attempts: list[AuditAttempt] = []
    by_path: dict[Path, list[AuditAttempt]] = {}
    malformed_rows = 0
    invalid_rows = 0
    for path in sorted(run_dir.glob("samples/s*/attempt*/api_audit.jsonl")):
        rows, malformed = read_jsonl(path)
        malformed_rows += malformed
        path_attempts, invalid = _extract_path_attempts(run_dir.name, path, rows)
        invalid_rows += invalid
        if path_attempts:
            by_path[path] = path_attempts
            attempts.extend(path_attempts)
    return attempts, by_path, malformed_rows, invalid_rows


def _extract_path_attempts(
    run_id: str,
    path: Path,
    rows: list[dict[str, Any]],
) -> tuple[list[AuditAttempt], int]:
    path_attempts: list[AuditAttempt] = []
    invalid_rows = 0
    for row in rows:
        if row.get("event") != "model_call_attempt":
            continue
        try:
            stage = LLMStage(str(row.get("stage") or row.get("category") or ""))
        except ValueError:
            continue
        if stage not in DEDUP_STAGES:
            continue
        input_sha256 = text_or_empty(row.get("input_sha256"))
        if not input_sha256:
            invalid_rows += 1
            continue
        path_attempts.append(
            AuditAttempt(
                run_id=run_id,
                stage=stage,
                audit_path=path,
                input_sha256=input_sha256,
                system_context_sha256=text_or_empty(row.get("system_context_sha256")),
                user_input_sha256=text_or_empty(row.get("user_input_sha256")),
                request_semantics_sha256=text_or_empty(row.get("request_semantics_sha256")),
                business_attempt_id=text_or_empty(row.get("business_attempt_id")),
                logical_request_id=text_or_empty(
                    row.get("logical_request_id") or row.get("correlation_id")
                ),
                status=text_or_empty(row.get("status")),
                http_status=int_or_none(row.get("http_status")),
                protocol_issue=text_or_empty(row.get("protocol_issue")),
                response_body_sha256=text_or_empty(row.get("response_body_sha256")),
                output_sha256=text_or_empty(row.get("output_sha256")),
            )
        )
    return path_attempts, invalid_rows


def _replace_identifiers(
    content: str,
    identifiers: dict[str, str],
) -> tuple[str, int, int]:
    matches: list[tuple[int, int, str, str]] = []
    for role, pattern in (("candidate", _CANDIDATE_ID), ("existing", _EXISTING_ID)):
        for match in pattern.finditer(content):
            matches.append((match.start(1), match.end(1), match.group(1), role))
    existing_header = content.find("Existing similar memories:")
    for match in _SINGLE_MEMORY_ID.finditer(content):
        role = (
            "existing" if existing_header >= 0 and match.start(1) > existing_header else "candidate"
        )
        matches.append((match.start(1), match.end(1), match.group(1), role))
    matches.sort(key=lambda item: (item[0], item[1]))

    parts: list[str] = []
    cursor = 0
    candidate_count = 0
    existing_count = 0
    for start, end, identifier, role in matches:
        if role == "candidate":
            candidate_count += 1
        else:
            existing_count += 1
        placeholder = identifiers.get(identifier)
        if placeholder is None:
            placeholder = f"__mem_eval_unit_{len(identifiers) + 1}__"
            identifiers[identifier] = placeholder
        parts.append(content[cursor:start])
        parts.append(placeholder)
        cursor = end
    parts.append(content[cursor:])
    return "".join(parts), candidate_count, existing_count


def normalize_dedup_request_with_map(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, int], dict[str, str]]:
    """Normalize structural MemoryUnit IDs and return normalized payload, counts, and ID map."""
    normalized = copy.deepcopy(dict(request))
    messages = normalized.get("messages")
    if not isinstance(messages, list):
        raise ValueError("request messages must be a list")
    identifiers: dict[str, str] = {}
    candidate_count = 0
    existing_count = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        normalized_content, candidates, existing = _replace_identifiers(content, identifiers)
        message["content"] = normalized_content
        candidate_count += candidates
        existing_count += existing
    if not identifiers:
        raise ValueError("dedup prompt has no structural candidate/existing identifiers")
    return (
        normalized,
        {
            "identifier_count": len(identifiers),
            "candidate_count": candidate_count,
            "existing_count": existing_count,
        },
        dict(identifiers),
    )


def normalize_dedup_request(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Replace structural MemoryUnit IDs while preserving request semantics."""
    normalized, metadata, _ = normalize_dedup_request_with_map(request)
    return normalized, metadata


def normalize_dedup_output(content: str, identifiers: Mapping[str, str]) -> str:
    """Replace structural MemoryUnit IDs in assistant output using the request placeholder map."""
    normalized = content
    for identifier, placeholder in sorted(
        identifiers.items(), key=lambda item: len(item[0]), reverse=True
    ):
        normalized = normalized.replace(identifier, placeholder)
    return normalized


def _request_payload(request: Mapping[str, Any]) -> tuple[LLMRequest, dict[str, str]]:
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("capture request has no messages")
    normalized_messages: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            raise ValueError("capture request message is not an object")
        normalized_messages.append(dict(message))
    llm_request = LLMRequest(
        model=request.get("model"),  # type: ignore[arg-type]
        messages=tuple(normalized_messages),
        reasoning_effort=request.get("reasoning_effort"),
        temperature=request.get("temperature"),
        max_tokens=request.get("max_tokens"),
        extra={str(key): value for key, value in request.items() if key not in _KNOWN_REQUEST_KEYS},
    )
    return llm_request, request_component_hashes(llm_request)


def _response_fields(response_body: str) -> tuple[str, str, dict[str, Any]]:
    payload = json.loads(response_body)
    if not isinstance(payload, dict):
        raise ValueError("response body is not an object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("response body has no choices")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ValueError("response choice is not an object")
    message = choice.get("message")
    if not isinstance(message, Mapping):
        raise ValueError("response choice has no message")
    content = message.get("content")
    if not isinstance(content, str):
        raise ValueError("response choice content is not a string")
    finish_reason = text_or_empty(choice.get("finish_reason"))
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        raise ValueError("response usage is not an object")
    return content, finish_reason, dict(usage)


def _validate_capture_header(row: Mapping[str, Any], run_id: str) -> tuple[str, LLMStage | None]:
    if row.get("event") != "model_io_capture":
        return "invalid_event", None
    try:
        stage = LLMStage(text_or_empty(row.get("stage")))
    except ValueError:
        return "invalid_stage", None
    if stage not in DEDUP_STAGES:
        return "invalid_stage", None
    if text_or_empty(row.get("run_id")) != run_id:
        return "run_id_mismatch", None
    if int_or_none(row.get("http_status")) != 200:
        return "non_2xx_capture", None
    if text_or_empty(row.get("protocol_issue")):
        return "protocol_issue", None
    if text_or_empty(row.get("finish_reason")) not in {"stop", ""}:
        return "non_cacheable_finish_reason", None
    return "", stage


def _find_matching_audit(
    stage: LLMStage,
    row: Mapping[str, Any],
    audit_rows: list[AuditAttempt],
) -> tuple[str, AuditAttempt | None]:
    business_attempt_id = text_or_empty(row.get("business_attempt_id"))
    if not business_attempt_id:
        return "missing_business_attempt_id", None
    matches = [
        audit
        for audit in audit_rows
        if audit.stage == stage and audit.business_attempt_id == business_attempt_id
    ]
    if len(matches) != 1:
        return "audit_link_mismatch", None
    audit = matches[0]
    if not audit.cacheable:
        return "audit_not_cacheable", None
    return "", audit


def _validate_capture_request(
    row: Mapping[str, Any],
    audit: AuditAttempt,
) -> tuple[str, dict[str, Any] | None, dict[str, int], dict[str, str]]:
    request = row.get("request")
    if not isinstance(request, Mapping):
        return "invalid_request", None, {}, {}
    try:
        llm_request, component_hashes = _request_payload(request)
    except (TypeError, ValueError):
        return "invalid_request", None, {}, {}
    request_sha256 = canonical_sha256(request)
    if request_sha256 != llm_request.sha256():
        return "request_not_canonical", None, {}, {}
    hash_fields = {
        "request_sha256": request_sha256,
        "system_context_sha256": component_hashes["system_context_sha256"],
        "user_input_sha256": component_hashes["user_input_sha256"],
        "request_semantics_sha256": component_hashes["request_semantics_sha256"],
    }
    for field, expected in hash_fields.items():
        if text_or_empty(row.get(field)) != expected:
            return f"{field}_mismatch", None, {}, {}
    audit_fields = {
        "input_sha256": request_sha256,
        "system_context_sha256": component_hashes["system_context_sha256"],
        "user_input_sha256": component_hashes["user_input_sha256"],
        "request_semantics_sha256": component_hashes["request_semantics_sha256"],
    }
    for field, expected in audit_fields.items():
        if text_or_empty(getattr(audit, field)) != expected:
            return f"audit_{field}_mismatch", None, {}, {}
    try:
        normalized, normalization, identifiers = normalize_dedup_request_with_map(request)
    except ValueError as exc:
        return f"normalization_failed:{exc}", None, {}, {}
    return "", normalized, normalization, identifiers


def _validate_capture_response(
    row: Mapping[str, Any],
    audit: AuditAttempt,
    stage: LLMStage,
) -> tuple[str, str]:
    response_body = row.get("response_body")
    if not isinstance(response_body, str):
        return "response_body_missing", ""
    response_body_sha256 = sha256_bytes(response_body.encode("utf-8"))
    if text_or_empty(row.get("response_body_sha256")) != response_body_sha256:
        return "response_body_sha256_mismatch", ""
    if audit.response_body_sha256 != response_body_sha256:
        return "audit_response_body_sha256_mismatch", ""

    assistant_content = row.get("assistant_content")
    if not isinstance(assistant_content, str) or not assistant_content.strip():
        return "assistant_content_missing", ""
    output_sha256 = sha256_bytes(assistant_content.encode("utf-8"))
    if text_or_empty(row.get("output_sha256")) != output_sha256:
        return "output_sha256_mismatch", ""
    if audit.output_sha256 != output_sha256:
        return "audit_output_sha256_mismatch", ""
    if protocol_issue(stage, assistant_content):
        return "assistant_protocol_issue", ""
    return _verify_parsed_response(row, response_body, assistant_content)


def _verify_parsed_response(
    row: Mapping[str, Any],
    response_body: str,
    assistant_content: str,
) -> tuple[str, str]:
    try:
        parsed_content, finish_reason, usage = _response_fields(response_body)
    except (TypeError, ValueError, json.JSONDecodeError):
        return "invalid_response_body", ""
    if parsed_content != assistant_content:
        return "assistant_content_mismatch", ""
    if finish_reason != text_or_empty(row.get("finish_reason")):
        return "finish_reason_mismatch", ""
    captured_usage = row.get("usage")
    if not isinstance(captured_usage, Mapping) or dict(captured_usage) != usage:
        return "usage_mismatch", ""
    return "", assistant_content


def validate_capture_row(
    row: Mapping[str, Any],
    *,
    run_id: str,
    audit_rows: list[AuditAttempt],
) -> tuple[str, dict[str, Any] | None]:
    """Validate one captured dedup IO row against its audit record and build shadow key."""
    error, stage = _validate_capture_header(row, run_id)
    if error or stage is None:
        return error, None
    error, audit = _find_matching_audit(stage, row, audit_rows)
    if error or audit is None:
        return error, None
    error, normalized, normalization, identifiers = _validate_capture_request(row, audit)
    if error or normalized is None:
        return error, None
    error, assistant_content = _validate_capture_response(row, audit, stage)
    if error:
        return error, None

    shadow_key = f"{stage.value}:{canonical_sha256(normalized)}"
    normalized_output = normalize_dedup_output(assistant_content, identifiers)
    normalized_output_sha256 = sha256_bytes(normalized_output.encode("utf-8"))
    return "", {
        "stage": stage,
        "shadow_key": shadow_key,
        "normalized_output_sha256": normalized_output_sha256,
        "candidate_count": normalization["candidate_count"],
        "existing_count": normalization["existing_count"],
    }


__all__ = [
    "DEDUP_STAGES",
    "AuditAttempt",
    "int_or_none",
    "load_audits",
    "normalize_dedup_output",
    "normalize_dedup_request",
    "normalize_dedup_request_with_map",
    "read_jsonl",
    "text_or_empty",
    "validate_capture_row",
]
