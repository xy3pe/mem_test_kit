"""Read-only feasibility analysis for a future dedup response cache."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..contracts.specs import canonical_sha256
from ..model_access.llm_request import LLMRequest
from ..model_access.llm_stage import LLMStage, protocol_issue
from ..model_access.model_io_capture import request_component_hashes

_DEDUP_STAGES = frozenset({LLMStage.DEDUP_BATCH, LLMStage.DEDUP_SINGLE})
_DECISION_THRESHOLD = 0.30
_MIN_RUNS_WITH_CAPTURE = 2
_CANDIDATE_ID = re.compile(r"(?m)^\[([^\]\r\n]+)\](?=:)")
_EXISTING_ID = re.compile(r"(?m)^[ \t]+e\|([^|\r\n]+)(?=\|)")
_SINGLE_MEMORY_ID = re.compile(
    r"(?m)^\[Memory ID:\s*([^\]\r\n]+)\]\s*$"
)


@dataclass(frozen=True)
class _AuditAttempt:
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
        return (
            self.status == "success"
            and self.http_status is not None
            and 200 <= self.http_status < 300
            and not self.protocol_issue
            and bool(self.output_sha256)
        )


def _read_jsonl(path: Path) -> tuple[list[dict[str, Any]], int]:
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


def _run_directories(root: Path) -> list[Path]:
    resolved = root.expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"input is not a directory: {resolved}")
    if (resolved / "samples").is_dir():
        return [resolved]
    runs = sorted(
        path
        for path in resolved.iterdir()
        if path.is_dir() and (path / "samples").is_dir()
    )
    if not runs:
        raise ValueError(f"no LongMemEval run directories found under: {resolved}")
    return runs


def _int_or_none(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _load_audits(
    run_dir: Path,
) -> tuple[list[_AuditAttempt], dict[Path, list[_AuditAttempt]], int, int]:
    attempts: list[_AuditAttempt] = []
    by_path: dict[Path, list[_AuditAttempt]] = {}
    malformed_rows = 0
    invalid_rows = 0
    for path in sorted(run_dir.glob("samples/s*/attempt*/api_audit.jsonl")):
        rows, malformed = _read_jsonl(path)
        malformed_rows += malformed
        path_attempts: list[_AuditAttempt] = []
        for row in rows:
            if row.get("event") != "model_call_attempt":
                continue
            try:
                stage = LLMStage(str(row.get("stage") or row.get("category") or ""))
            except ValueError:
                continue
            if stage not in _DEDUP_STAGES:
                continue
            input_sha256 = _text(row.get("input_sha256"))
            if not input_sha256:
                invalid_rows += 1
                continue
            attempt = _AuditAttempt(
                run_id=run_dir.name,
                stage=stage,
                audit_path=path,
                input_sha256=input_sha256,
                system_context_sha256=_text(row.get("system_context_sha256")),
                user_input_sha256=_text(row.get("user_input_sha256")),
                request_semantics_sha256=_text(
                    row.get("request_semantics_sha256")
                ),
                business_attempt_id=_text(row.get("business_attempt_id")),
                logical_request_id=_text(
                    row.get("logical_request_id") or row.get("correlation_id")
                ),
                status=_text(row.get("status")),
                http_status=_int_or_none(row.get("http_status")),
                protocol_issue=_text(row.get("protocol_issue")),
                response_body_sha256=_text(row.get("response_body_sha256")),
                output_sha256=_text(row.get("output_sha256")),
            )
            path_attempts.append(attempt)
            attempts.append(attempt)
        if path_attempts:
            by_path[path] = path_attempts
    return attempts, by_path, malformed_rows, invalid_rows


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return round(numerator / denominator, 6)


def _reuse_stats(keys_by_run: list[list[str]]) -> dict[str, Any]:
    prior_keys: set[str] = set()
    all_keys: set[str] = set()
    total = 0
    within_run_duplicates = 0
    cross_run_reused = 0
    per_run: list[dict[str, Any]] = []
    for keys in keys_by_run:
        seen_in_run: set[str] = set()
        unique_in_run: set[str] = set()
        run_cross_run_reused = 0
        run_within_duplicates = 0
        for key in keys:
            total += 1
            all_keys.add(key)
            unique_in_run.add(key)
            if key in seen_in_run:
                within_run_duplicates += 1
                run_within_duplicates += 1
            if key in prior_keys:
                cross_run_reused += 1
                run_cross_run_reused += 1
            seen_in_run.add(key)
        per_run.append(
            {
                "attempts": len(keys),
                "unique_keys": len(unique_in_run),
                "within_run_duplicate_attempts": run_within_duplicates,
                "cross_run_reused_attempts": run_cross_run_reused,
            }
        )
        prior_keys.update(unique_in_run)
    return {
        "attempts": total,
        "unique_keys": len(all_keys),
        "within_run_duplicate_attempts": within_run_duplicates,
        "cross_run_reused_attempts": cross_run_reused,
        "cross_run_savings_ratio": _ratio(cross_run_reused, total),
        "runs": per_run,
    }


def _replace_identifiers(
    content: str,
    identifiers: dict[str, str],
) -> tuple[str, int, int]:
    matches: list[tuple[int, int, str, str]] = []
    for role, pattern in (
        ("candidate", _CANDIDATE_ID),
        ("existing", _EXISTING_ID),
    ):
        for match in pattern.finditer(content):
            matches.append((match.start(1), match.end(1), match.group(1), role))
    existing_header = content.find("Existing similar memories:")
    for match in _SINGLE_MEMORY_ID.finditer(content):
        role = (
            "existing"
            if existing_header >= 0 and match.start(1) > existing_header
            else "candidate"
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
            placeholder = f"__mem2_unit_{len(identifiers) + 1}__"
            identifiers[identifier] = placeholder
        parts.append(content[cursor:start])
        parts.append(placeholder)
        cursor = end
    parts.append(content[cursor:])
    return "".join(parts), candidate_count, existing_count


def normalize_dedup_request(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Replace structural MemoryUnit IDs while preserving request semantics."""

    normalized, metadata, _ = _normalize_dedup_request(request)
    return normalized, metadata


def _normalize_dedup_request(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, int], dict[str, str]]:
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
        normalized_content, candidates, existing = _replace_identifiers(
            content, identifiers
        )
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


def _request_payload(request: Mapping[str, Any]) -> tuple[LLMRequest, dict[str, str]]:
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("capture request has no messages")
    normalized_messages: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            raise ValueError("capture request message is not an object")
        normalized_messages.append(dict(message))
    known_keys = {
        "model",
        "messages",
        "reasoning_effort",
        "temperature",
        "max_tokens",
    }
    llm_request = LLMRequest(
        model=request.get("model"),
        messages=tuple(normalized_messages),
        reasoning_effort=request.get("reasoning_effort"),
        temperature=request.get("temperature"),
        max_tokens=request.get("max_tokens"),
        extra={
            str(key): value
            for key, value in request.items()
            if key not in known_keys
        },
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
    finish_reason = _text(choice.get("finish_reason"))
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        raise ValueError("response usage is not an object")
    return content, finish_reason, dict(usage)


def _capture_error(
    row: Mapping[str, Any],
    *,
    run_id: str,
    audit_rows: list[_AuditAttempt],
) -> tuple[str, None] | tuple[str, dict[str, Any]]:
    if row.get("event") != "model_io_capture":
        return "invalid_event", None
    try:
        stage = LLMStage(_text(row.get("stage")))
    except ValueError:
        return "invalid_stage", None
    if stage not in _DEDUP_STAGES:
        return "invalid_stage", None
    if _text(row.get("run_id")) != run_id:
        return "run_id_mismatch", None
    if _int_or_none(row.get("http_status")) != 200:
        return "non_2xx_capture", None
    if _text(row.get("protocol_issue")):
        return "protocol_issue", None
    if _text(row.get("finish_reason")) not in {"stop", ""}:
        return "non_cacheable_finish_reason", None

    business_attempt_id = _text(row.get("business_attempt_id"))
    if not business_attempt_id:
        return "missing_business_attempt_id", None
    matches = [
        audit
        for audit in audit_rows
        if audit.stage == stage
        and audit.business_attempt_id == business_attempt_id
    ]
    if len(matches) != 1:
        return "audit_link_mismatch", None
    audit = matches[0]
    if not audit.cacheable:
        return "audit_not_cacheable", None

    request = row.get("request")
    if not isinstance(request, Mapping):
        return "invalid_request", None
    try:
        llm_request, component_hashes = _request_payload(request)
    except (TypeError, ValueError):
        return "invalid_request", None
    request_sha256 = canonical_sha256(request)
    if request_sha256 != llm_request.sha256():
        return "request_not_canonical", None
    hash_fields = {
        "request_sha256": request_sha256,
        "system_context_sha256": component_hashes["system_context_sha256"],
        "user_input_sha256": component_hashes["user_input_sha256"],
        "request_semantics_sha256": component_hashes["request_semantics_sha256"],
    }
    for field, expected in hash_fields.items():
        if _text(row.get(field)) != expected:
            return f"{field}_mismatch", None
    audit_fields = {
        "input_sha256": request_sha256,
        "system_context_sha256": component_hashes["system_context_sha256"],
        "user_input_sha256": component_hashes["user_input_sha256"],
        "request_semantics_sha256": component_hashes["request_semantics_sha256"],
    }
    for field, expected in audit_fields.items():
        if _text(getattr(audit, field)) != expected:
            return f"audit_{field}_mismatch", None

    try:
        normalized, normalization, identifiers = _normalize_dedup_request(request)
    except ValueError as exc:
        return f"normalization_failed:{exc}", None

    response_body = row.get("response_body")
    if not isinstance(response_body, str):
        return "response_body_missing", None
    response_body_sha256 = hashlib.sha256(response_body.encode("utf-8")).hexdigest()
    if _text(row.get("response_body_sha256")) != response_body_sha256:
        return "response_body_sha256_mismatch", None
    if audit.response_body_sha256 != response_body_sha256:
        return "audit_response_body_sha256_mismatch", None

    assistant_content = row.get("assistant_content")
    if not isinstance(assistant_content, str) or not assistant_content.strip():
        return "assistant_content_missing", None
    output_sha256 = hashlib.sha256(assistant_content.encode("utf-8")).hexdigest()
    if _text(row.get("output_sha256")) != output_sha256:
        return "output_sha256_mismatch", None
    if audit.output_sha256 != output_sha256:
        return "audit_output_sha256_mismatch", None
    if protocol_issue(stage, assistant_content):
        return "assistant_protocol_issue", None

    try:
        parsed_content, finish_reason, usage = _response_fields(response_body)
    except (TypeError, ValueError, json.JSONDecodeError):
        return "invalid_response_body", None
    if parsed_content != assistant_content:
        return "assistant_content_mismatch", None
    if finish_reason != _text(row.get("finish_reason")):
        return "finish_reason_mismatch", None
    captured_usage = row.get("usage")
    if not isinstance(captured_usage, Mapping) or dict(captured_usage) != usage:
        return "usage_mismatch", None

    shadow_key = f"{stage.value}:{canonical_sha256(normalized)}"
    normalized_output = _normalize_dedup_output(assistant_content, identifiers)
    normalized_output_sha256 = hashlib.sha256(
        normalized_output.encode("utf-8")
    ).hexdigest()
    return "", {
        "stage": stage,
        "shadow_key": shadow_key,
        "normalized_output_sha256": normalized_output_sha256,
        "candidate_count": normalization["candidate_count"],
        "existing_count": normalization["existing_count"],
    }


def _normalize_dedup_output(
    content: str,
    identifiers: Mapping[str, str],
) -> str:
    normalized = content
    for identifier, placeholder in sorted(
        identifiers.items(), key=lambda item: len(item[0]), reverse=True
    ):
        normalized = normalized.replace(identifier, placeholder)
    return normalized


def _prompt_versions(attempts: Iterable[_AuditAttempt]) -> dict[str, Any]:
    grouped: dict[str, Counter[str]] = {
        stage.value: Counter() for stage in sorted(_DEDUP_STAGES, key=lambda item: item.value)
    }
    missing: Counter[str] = Counter()
    for attempt in attempts:
        if attempt.cacheable and attempt.system_context_sha256:
            grouped[attempt.stage.value][attempt.system_context_sha256] += 1
        elif attempt.cacheable:
            missing[attempt.stage.value] += 1
    return {
        stage: {
            "distinct_system_context_hashes": len(counts),
            "counts": dict(sorted(counts.items())),
            "missing_system_context_hashes": missing[stage],
        }
        for stage, counts in grouped.items()
    }


def analyze_dedup_feasibility(results_root: str | Path) -> dict[str, Any]:
    run_dirs = _run_directories(Path(results_root))
    run_ids = [path.name for path in run_dirs]
    all_attempts: list[_AuditAttempt] = []
    attempts_by_run: list[list[_AuditAttempt]] = []
    audits_by_path: dict[Path, list[_AuditAttempt]] = {}
    malformed_audit_rows = 0
    invalid_audit_rows = 0
    audit_files = 0

    for run_dir in run_dirs:
        attempts, by_path, malformed, invalid = _load_audits(run_dir)
        audit_files += len(
            list(run_dir.glob("samples/s*/attempt*/api_audit.jsonl"))
        )
        all_attempts.extend(attempts)
        attempts_by_run.append(attempts)
        audits_by_path.update(by_path)
        malformed_audit_rows += malformed
        invalid_audit_rows += invalid

    raw_keys_by_run = [
        [f"{attempt.stage.value}:{attempt.input_sha256}" for attempt in attempts]
        for attempts in attempts_by_run
    ]
    raw = _reuse_stats(raw_keys_by_run)
    raw["audit_files"] = audit_files
    raw["malformed_rows"] = malformed_audit_rows
    raw["invalid_rows"] = invalid_audit_rows
    raw["cacheable_attempts"] = sum(
        1 for attempt in all_attempts if attempt.cacheable
    )
    raw["by_stage"] = {}
    for stage in sorted(_DEDUP_STAGES, key=lambda item: item.value):
        stage_stats = _reuse_stats(
            [
                [
                    f"{attempt.stage.value}:{attempt.input_sha256}"
                    for attempt in attempts
                    if attempt.stage == stage
                ]
                for attempts in attempts_by_run
            ]
        )
        stage_attempts = [
            attempt for attempt in all_attempts if attempt.stage == stage
        ]
        stage_stats["cacheable_attempts"] = sum(
            1 for attempt in stage_attempts if attempt.cacheable
        )
        raw["by_stage"][stage.value] = stage_stats
    raw["prompt_versions"] = _prompt_versions(all_attempts)

    capture_files = 0
    capture_rows = 0
    malformed_capture_rows = 0
    invalid_capture_rows = 0
    valid_capture_rows = 0
    invalid_reasons: Counter[str] = Counter()
    runs_with_any_capture: set[str] = set()
    runs_with_valid_capture: set[str] = set()
    capture_by_stage: Counter[str] = Counter()
    valid_by_stage: Counter[str] = Counter()
    candidate_counts: Counter[int] = Counter()
    existing_counts: Counter[int] = Counter()
    seen_capture_ids: set[tuple[str, str, str]] = set()
    valid_capture_by_run: list[list[str]] = [[] for _ in run_dirs]
    outputs_by_shadow_key: dict[str, set[str]] = {}

    for run_index, run_dir in enumerate(run_dirs):
        capture_paths = sorted(
            run_dir.glob(
                "samples/s*/attempt*/diagnostics/model_io_capture.jsonl"
            )
        )
        capture_files += len(capture_paths)
        for capture_path in capture_paths:
            rows, malformed = _read_jsonl(capture_path)
            malformed_capture_rows += malformed
            if malformed or rows:
                runs_with_any_capture.add(run_dir.name)
            audit_path = capture_path.parent.parent / "api_audit.jsonl"
            audit_rows = audits_by_path.get(audit_path, [])
            for row in rows:
                capture_rows += 1
                stage_text = _text(row.get("stage"))
                capture_by_stage[stage_text or "unknown"] += 1
                error, metadata = _capture_error(
                    row,
                    run_id=run_dir.name,
                    audit_rows=audit_rows,
                )
                capture_id = (
                    run_dir.name,
                    stage_text,
                    _text(row.get("business_attempt_id")),
                )
                if not error and capture_id in seen_capture_ids:
                    error = "duplicate_capture"
                if error:
                    invalid_capture_rows += 1
                    invalid_reasons[error.split(":", 1)[0]] += 1
                    continue
                seen_capture_ids.add(capture_id)
                valid_capture_rows += 1
                runs_with_valid_capture.add(run_dir.name)
                stage = metadata["stage"]
                valid_by_stage[stage.value] += 1
                candidate_counts[int(metadata["candidate_count"])] += 1
                existing_counts[int(metadata["existing_count"])] += 1
                shadow_key = str(metadata["shadow_key"])
                valid_capture_by_run[run_index].append(shadow_key)
                outputs_by_shadow_key.setdefault(shadow_key, set()).add(
                    str(metadata["normalized_output_sha256"])
                )

    conflicting_key_count = sum(
        1 for outputs in outputs_by_shadow_key.values() if len(outputs) > 1
    )
    shadow = _reuse_stats(valid_capture_by_run)
    shadow["by_stage"] = {}
    for stage in sorted(_DEDUP_STAGES, key=lambda item: item.value):
        stage_stats = _reuse_stats(
            [
                [
                    key
                    for key in keys
                    if key.startswith(f"{stage.value}:")
                ]
                for keys in valid_capture_by_run
            ]
        )
        shadow["by_stage"][stage.value] = stage_stats
    shadow["conflicting_key_count"] = conflicting_key_count

    captures = {
        "files": capture_files,
        "rows": capture_rows,
        "malformed_rows": malformed_capture_rows,
        "valid_rows": valid_capture_rows,
        "invalid_rows": invalid_capture_rows,
        "runs_with_any_capture": len(runs_with_any_capture),
        "runs_with_valid_capture": len(runs_with_valid_capture),
        "by_stage": dict(sorted(capture_by_stage.items())),
        "valid_by_stage": dict(sorted(valid_by_stage.items())),
        "candidate_count_distribution": {
            str(key): value for key, value in sorted(candidate_counts.items())
        },
        "existing_count_distribution": {
            str(key): value for key, value in sorted(existing_counts.items())
        },
        "invalid_reasons": dict(sorted(invalid_reasons.items())),
    }

    invalid_capture_evidence = malformed_capture_rows + invalid_capture_rows
    reasons: list[str] = []
    if not capture_rows and not malformed_capture_rows:
        decision = "blocked_pending_capture"
        reasons.append("no_complete_capture")
    elif len(runs_with_any_capture) < _MIN_RUNS_WITH_CAPTURE:
        decision = "blocked_pending_capture"
        reasons.append("insufficient_cross_run_capture")
    elif invalid_capture_evidence:
        decision = "no_go"
        reasons.append("capture_validation_failed")
    elif len(runs_with_valid_capture) < _MIN_RUNS_WITH_CAPTURE:
        decision = "no_go"
        reasons.append("insufficient_valid_run_capture")
    elif conflicting_key_count:
        decision = "no_go"
        reasons.append("shadow_key_output_conflict")
    elif (
        shadow["cross_run_savings_ratio"] is not None
        and shadow["cross_run_savings_ratio"] >= _DECISION_THRESHOLD
    ):
        decision = "proceed_to_shadow"
        reasons.append("shadow_gain_above_threshold")
    else:
        decision = "no_go"
        reasons.append("shadow_gain_below_threshold")

    for index, run_dir in enumerate(run_dirs):
        stats = raw["runs"][index]
        stats["run_id"] = run_dir.name
        stats["capture_shadow_attempts"] = len(valid_capture_by_run[index])

    return {
        "schema_version": 1,
        "report_kind": "dedup_cache_feasibility",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input": str(Path(results_root).expanduser().resolve()),
        "run_ids": run_ids,
        "threshold": {
            "cross_run_savings_ratio": _DECISION_THRESHOLD,
            "minimum_runs_with_capture": _MIN_RUNS_WITH_CAPTURE,
        },
        "decision": decision,
        "reasons": reasons,
        "raw": raw,
        "captures": captures,
        "shadow": shadow,
    }
