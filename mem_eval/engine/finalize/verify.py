"""Attempt manifest, artifact/hash validation, health checks, and completion checks."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.hashing import sha256_file
from mem_eval.storage.run_store import RunStore, SchedulerSnapshot


class FinalizeError(RuntimeError):
    """An attempt or run cannot be accepted into the formal result set."""


class AttemptValidationError(FinalizeError):
    """An attempt violates its formal sample contract."""


class AttemptUnhealthy(FinalizeError):
    """Retrieval infrastructure failed during an otherwise completed attempt."""


_EXPLICIT_DEGRADATION = re.compile(
    r"Retriever\.recall degraded:.*channel=(?:vector|keyword)", re.IGNORECASE
)
_FAILURE_LEVEL = re.compile(r"(?:^|[\s\[|])(?:WARNING|ERROR|CRITICAL)(?:[\s\]|:]|$)")
_VECTOR_FAILURE = re.compile(
    r"VectorIndexBuilder:.*(?:failed|failure|exception|traceback)", re.IGNORECASE
)
_EMBED_FAILURE = re.compile(r"Embedder\.embed failed", re.IGNORECASE)
_KNOWN_BACKEND_FAILURE = re.compile(
    r"left side of ['\"]?in['\"]? must be a field reference|Illegal uri:",
    re.IGNORECASE,
)

_REQUIRED_ATTEMPT_FILES = (
    "result.json",
    "api_audit.jsonl",
    "artifacts/artifact_manifest.json",
    "artifacts/pre_dedup_candidates.json",
    "artifacts/persisted_memory_units.json",
    "artifacts/retrieval_audit.json",
)
_EXPECTED_ANSWER_PROMPT_SHA256 = "59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf"


@dataclass(frozen=True)
class AttemptManifest:
    """Persisted SHA-256 manifest and API audit summary for one sample attempt."""

    path: Path
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class HealthCheck:
    """Result of scanning a sample attempt log for retrieval degradation signals."""

    healthy: bool
    audit_path: Path
    matches: tuple[Mapping[str, object], ...]


@dataclass(frozen=True)
class AttemptValidation:
    """Verified formal sample attempt references and manifest."""

    result_path: Path
    attempt_dir: Path
    manifest: Mapping[str, Any]


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _required_files(attempt_dir: Path) -> tuple[Path, ...]:
    paths = tuple(attempt_dir / relative for relative in _REQUIRED_ATTEMPT_FILES)
    for path in paths:
        if not path.is_file() or path.stat().st_size <= 0:
            raise FinalizeError(f"missing required attempt artifact: {path}")
    return paths


def build_attempt_manifest(attempt_dir: str | Path) -> AttemptManifest:
    """Hash required attempt artifacts and write ``attempt_manifest.json`` atomically."""
    attempt = Path(attempt_dir)
    required = _required_files(attempt)
    result = _read_json(required[0])
    artifact_manifest = _read_json(required[2])
    api_rows = [
        json.loads(line)
        for line in required[1].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    categories = Counter(str(row.get("category", "")) for row in api_rows)
    statuses = Counter(str(row.get("status", "")) for row in api_rows)
    failure_classes = Counter(
        str(row.get("failure_class", ""))
        for row in api_rows
        if row.get("status") == "error" and row.get("failure_class")
    )
    success_rows = [row for row in api_rows if row.get("status") == "success"]
    successful_categories = Counter(str(row.get("category", "")) for row in success_rows)
    successful_logical_calls = {str(row.get("correlation_id", "")) for row in success_rows}
    payload: dict[str, Any] = {
        "schema_version": 1,
        "query_id": result.get("cases", [{}])[0].get("query_id", ""),
        "api_audit_rows": len(api_rows),
        "api_categories": dict(sorted(categories.items())),
        "api_statuses": dict(sorted(statuses.items())),
        "api_failure_classes": dict(sorted(failure_classes.items())),
        "successful_logical_calls": len(successful_logical_calls)
        - (1 if "" in successful_logical_calls else 0),
        "successful_logical_calls_by_category": dict(sorted(successful_categories.items())),
        "pre_dedup_candidate_count": artifact_manifest.get("pre_dedup_candidate_count"),
        "pre_dedup_memory_unit_count": artifact_manifest.get("pre_dedup_memory_unit_count"),
        "persisted_memory_unit_count": artifact_manifest.get("persisted_memory_unit_count"),
        "storage_recall_call_count": artifact_manifest.get("storage_recall_call_count"),
        "files": {
            str(path.relative_to(attempt)): {
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
            }
            for path in required
        },
    }
    path = attempt / "attempt_manifest.json"
    atomic_write_json(path, payload)
    return AttemptManifest(path=path, payload=payload)


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def temporal_record_is_valid(record: Mapping[str, Any]) -> bool:
    """Validate temporal ordering and date metadata on a QA/cutoff record."""
    count = record.get("context_count")
    dates = record.get("context_dates")
    message_dates = record.get("context_message_dates")
    event_dates = record.get("context_event_dates")
    retrieval_ranks = record.get("context_retrieval_ranks")
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        return False
    if not isinstance(message_dates, list) or not isinstance(retrieval_ranks, list):
        return False
    arrays = (dates, message_dates, event_dates, retrieval_ranks)
    if any(not isinstance(values, list) or len(values) != count for values in arrays):
        return False
    if record.get("context_order") != "rrf_retrieval_order_after_cutoff":
        return False
    if sorted(retrieval_ranks) != list(range(1, count + 1)):
        return False
    if any(not value for value in message_dates) or dates != message_dates:
        return False
    try:
        for value in message_dates:
            _parse_time(value)
    except (TypeError, ValueError):
        return False
    return retrieval_ranks == list(range(1, count + 1))


def reason_for(line: str) -> str | None:
    """Classify one log line into a retrieval degradation reason, if any."""
    if _EXPLICIT_DEGRADATION.search(line):
        return "retriever_channel_degraded"
    vector_match = _VECTOR_FAILURE.search(line)
    if vector_match and _FAILURE_LEVEL.search(line[: vector_match.start()]):
        return "vector_index_builder_error"
    embed_match = _EMBED_FAILURE.search(line)
    if embed_match and _FAILURE_LEVEL.search(line[: embed_match.start()]):
        return "embedder_error"
    backend_match = _KNOWN_BACKEND_FAILURE.search(line)
    if backend_match:
        has_level = bool(_FAILURE_LEVEL.search(line[: backend_match.start()]))
        if has_level or line.startswith("Traceback"):
            return "backend_query_error"
    return None


def check_attempt_health(
    run_log: str | Path,
    audit_path: str | Path,
) -> HealthCheck:
    """Scan an attempt log for retrieval degradation and write the health audit."""
    log = Path(run_log)
    audit = Path(audit_path)
    matches: list[dict[str, object]] = []
    if log.exists():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        for lineno, line in enumerate(lines, start=1):
            reason = reason_for(line)
            if reason:
                matches.append({"line": lineno, "reason": reason, "text": line[:500]})
    payload = {"healthy": not matches, "log": str(log), "matches": matches}
    atomic_write_json(audit, payload)
    result = HealthCheck(healthy=not matches, audit_path=audit, matches=tuple(matches))
    if matches:
        raise AttemptUnhealthy(f"retrieval health check failed with {len(matches)} match(es)")
    return result


def _metric_value(payload: Mapping[str, Any], name: str) -> float | None:
    metric = (payload.get("metrics") or {}).get(name, {})
    value = metric.get("value") if isinstance(metric, Mapping) else None
    return value if isinstance(value, (int, float)) else None


def _reasoning_effort_configuration_valid(protocol: Mapping[str, Any], key: str) -> bool:
    if key not in protocol:
        return False
    value = protocol[key]
    return value is None or (isinstance(value, str) and bool(value))


def _reasoning_effort_matches(
    protocol: Mapping[str, Any],
    qa_success_rows: list[Mapping[str, Any]],
) -> bool:
    expected = {
        "answer": protocol.get("answer_reasoning_effort"),
        "judge": protocol.get("judge_reasoning_effort"),
    }
    valid_config = all(
        _reasoning_effort_configuration_valid(protocol, f"{category}_reasoning_effort")
        for category in expected
    )
    if not valid_config:
        return False
    return all(
        row.get("reasoning_effort") == expected.get(str(row.get("category", "")))
        for row in qa_success_rows
    )


def _check_case_and_latency(payload: Mapping[str, Any]) -> dict[str, bool]:
    cases = payload.get("cases", [])
    single_case = isinstance(cases, list) and len(cases) == 1
    retrieval_e2e_ms = cases[0].get("memory_retrieval_e2e_wall_ms") if single_case else None
    storage_recall_ms = cases[0].get("storage_recall_wall_ms") if single_case else None
    retrieval_e2e_metric = _metric_value(payload, "memory_retrieval_e2e_wall_ms.avg")
    storage_recall_metric = _metric_value(payload, "storage_recall_wall_ms.avg")
    return {
        "dataset": payload.get("dataset") == "longmemeval",
        "one_query": payload.get("n_queries") == 1,
        "one_case": single_case,
        "retrieval_e2e_positive": isinstance(retrieval_e2e_ms, (int, float))
        and retrieval_e2e_ms > 0,
        "storage_recall_positive": isinstance(storage_recall_ms, (int, float))
        and storage_recall_ms > 0,
        "retrieval_not_faster_than_backend": (
            isinstance(retrieval_e2e_ms, (int, float))
            and isinstance(storage_recall_ms, (int, float))
            and retrieval_e2e_ms >= storage_recall_ms
        ),
        "retrieval_e2e_metric": (
            isinstance(retrieval_e2e_metric, (int, float)) and retrieval_e2e_metric > 0
        ),
        "storage_recall_metric": (
            isinstance(storage_recall_metric, (int, float)) and storage_recall_metric > 0
        ),
    }


def _cutoff_contents_valid(value: Mapping[str, Any]) -> bool:
    contents = value.get("context_contents")
    if not isinstance(contents, list) or len(contents) != value.get("context_count"):
        return False
    return sum(len(item) for item in contents) == value.get("context_chars")


def _check_qa_cutoffs(payload: Mapping[str, Any]) -> dict[str, bool]:
    records = payload.get("qa_records", [])
    single_record = isinstance(records, list) and len(records) == 1
    record = records[0] if single_record else {}
    cutoffs = record.get("cutoffs", {}) if isinstance(record, Mapping) else {}
    return {
        "one_qa_record": single_record,
        "model_answer": bool(str(record.get("model_answer", "")).strip()),
        "judge_parsed": isinstance(record.get("judge_parsed"), bool),
        "cutoffs": set(cutoffs) == {"10", "20", "50"},
        "cutoff_answers": all(
            bool(str(value.get("model_answer", "")).strip()) for value in cutoffs.values()
        ),
        "cutoff_judge_parsed": all(
            isinstance(value.get("judge_parsed"), bool) for value in cutoffs.values()
        ),
        "cutoff_temporal": all(temporal_record_is_valid(value) for value in cutoffs.values()),
        "cutoff_contents": all(_cutoff_contents_valid(value) for value in cutoffs.values()),
        "temporal": temporal_record_is_valid(record),
    }


def _check_protocol(protocol: Mapping[str, Any]) -> dict[str, bool]:
    return {
        "protocol_version": protocol.get("version") == "0804",
        "context_mode": protocol.get("context_mode") == "full_haystack",
        "granularity": protocol.get("granularity") == "dialogue_turn",
        "dialogue_turn_max_chars": protocol.get("dialogue_turn_max_chars") == 4096,
        "oversized_dialogue_turn": protocol.get("oversized_dialogue_turn") == "sentence_fallback",
        "extraction_fidelity_mode": protocol.get("extraction_fidelity_mode") is False,
        "chunk_size": protocol.get("chunk_size") == 1024,
        "recall_top_k": protocol.get("recall_top_k") == 200,
        "answer_cutoffs": protocol.get("answer_cutoffs") == [50, 10, 20],
        "infer": protocol.get("infer") is True,
        "raw_fallback": protocol.get("raw_fallback") is False,
        "raw_always": protocol.get("raw_always") is False,
        "answer_prompt_profile": protocol.get("answer_prompt_profile") == "mem0_longmemeval",
        "answer_prompt_sha256": (
            protocol.get("answer_prompt_sha256") == _EXPECTED_ANSWER_PROMPT_SHA256
        ),
        "answer_temperature": protocol.get("answer_temperature") == 0.0,
        "judge_max_tokens": protocol.get("judge_max_tokens") == 4096,
        "judge_prompt_profile": protocol.get("judge_prompt_profile") == "mem0_longmemeval",
        "artifact_schema": protocol.get("artifact_schema") == "longmemeval_lossless_evidence_v1",
        "llm_token_limit_disabled": protocol.get("llm_token_limit_enabled") is False,
        "answer_reasoning_effort": _reasoning_effort_configuration_valid(
            protocol, "answer_reasoning_effort"
        ),
        "judge_reasoning_effort": _reasoning_effort_configuration_valid(
            protocol, "judge_reasoning_effort"
        ),
        "stage_contract": protocol.get("model_access_stage_contract") == "explicit_v1",
    }


def _check_artifacts_and_audit(
    attempt: Path,
    protocol: Mapping[str, Any],
    attempt_manifest: Mapping[str, Any],
) -> dict[str, bool]:
    api_path = attempt / "api_audit.jsonl"
    api_rows = [
        json.loads(line)
        for line in api_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    qa_success_rows = [
        row
        for row in api_rows
        if row.get("status") == "success" and row.get("category") in {"answer", "judge"}
    ]
    qa_categories = [str(row.get("category", "")) for row in qa_success_rows]
    qa_correlation_ids = {str(row.get("correlation_id", "")) for row in qa_success_rows}

    artifact_dir = attempt / "artifacts"
    pre_dedup = _read_json(artifact_dir / "pre_dedup_candidates.json")
    persisted = _read_json(artifact_dir / "persisted_memory_units.json")
    retrieval = _read_json(artifact_dir / "retrieval_audit.json")
    artifact_manifest = _read_json(artifact_dir / "artifact_manifest.json")
    retrieval_queries = retrieval.get("queries", [])
    retrieval_query = (
        retrieval_queries[0]
        if isinstance(retrieval_queries, list) and len(retrieval_queries) == 1
        else {}
    )
    retrieval_observation = (
        retrieval_query.get("observation", {}) if isinstance(retrieval_query, Mapping) else {}
    )
    manifest_hashes_valid = all(
        (attempt / relative).is_file() and sha256_file(attempt / relative) == info.get("sha256")
        for relative, info in attempt_manifest.get("files", {}).items()
    )
    token_limit_enabled = protocol.get("llm_token_limit_enabled")
    expected_answer_max = protocol.get("answer_max_tokens") if token_limit_enabled else None
    expected_judge_max = protocol.get("judge_max_tokens") if token_limit_enabled else None
    return {
        "candidate_count": pre_dedup.get("candidate_count", 0) > 0,
        "pre_dedup_unit_count": pre_dedup.get("memory_unit_count", 0) > 0,
        "pre_dedup_calls": len(pre_dedup.get("calls", [])) > 0,
        "persisted_count": persisted.get("count", 0) > 0,
        "persisted_units": persisted.get("count") == len(persisted.get("memory_units", [])),
        "one_retrieval_query": len(retrieval_queries) == 1,
        "storage_recall_calls": retrieval_observation.get("storage_recall_call_count") == 1,
        "storage_recall_wall": retrieval_observation.get("storage_recall_wall_ms", 0) > 0,
        "retrieval_e2e_wall": retrieval_observation.get("public_wall_ms", 0) > 0,
        "artifact_storage_recall_calls": artifact_manifest.get("storage_recall_call_count") == 1,
        "api_rows": len(api_rows) >= 6,
        "qa_success_rows": len(qa_success_rows) == 6,
        "qa_correlation_ids": len(qa_correlation_ids) == 6 and "" not in qa_correlation_ids,
        "answer_count": qa_categories.count("answer") == 3,
        "judge_count": qa_categories.count("judge") == 3,
        "nonempty_qa": all(row.get("empty_response") is False for row in qa_success_rows),
        "max_tokens": all(
            row.get("max_tokens")
            == (expected_answer_max if row.get("category") == "answer" else expected_judge_max)
            for row in qa_success_rows
        ),
        "reasoning_effort": _reasoning_effort_matches(protocol, qa_success_rows),
        "query_id": bool(attempt_manifest.get("query_id")),
        "manifest_file_count": len(attempt_manifest.get("files", {})) == 6,
        "manifest_hashes": manifest_hashes_valid,
    }


def validate_sample_attempt(
    result_path: str | Path,
    attempt_dir: str | Path,
) -> AttemptValidation:
    """Validate formal LongMemEval sample attempt artifacts, protocol, and hashes."""
    result_file = Path(result_path)
    attempt = Path(attempt_dir)
    manifest_path = attempt / "attempt_manifest.json"
    if not manifest_path.is_file():
        raise FinalizeError(f"missing attempt manifest: {manifest_path}")
    payload = _read_json(result_file)
    protocol = payload.get("evaluation_protocol", {})
    attempt_manifest = _read_json(manifest_path)

    checks: dict[str, bool] = {}
    checks.update(_check_case_and_latency(payload))
    checks.update(_check_qa_cutoffs(payload))
    checks.update(_check_protocol(protocol))
    checks.update(_check_artifacts_and_audit(attempt, protocol, attempt_manifest))

    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise AttemptValidationError("attempt validation failed: " + ", ".join(failed))
    return AttemptValidation(
        result_path=result_file,
        attempt_dir=attempt,
        manifest=attempt_manifest,
    )


def validate_scheduler_success(
    store: RunStore,
    run_id: str,
    expected_sample_ids: tuple[int, ...],
    *,
    snapshot: SchedulerSnapshot | None = None,
) -> None:
    """Require each sample's latest attempt to be successful.

    Historic failed attempts are audit records, not run-wide failures, after a
    later attempt succeeds.
    """
    resolved = snapshot or store.scheduler_snapshot(run_id)
    if not resolved.terminal:
        raise FinalizeError(
            "run scheduler is not terminal: "
            f"state={resolved.schedule.state} queued={resolved.queued} "
            f"running={resolved.running}"
        )
    latest_by_sample: dict[int, Any] = {}
    for job in store.list_scheduler_jobs(run_id):
        if job.kind != "longmemeval.sample":
            continue
        previous = latest_by_sample.get(job.sample_id)
        if previous is None or job.sample_attempt > previous.sample_attempt:
            latest_by_sample[job.sample_id] = job
    missing = [sample_id for sample_id in expected_sample_ids if sample_id not in latest_by_sample]
    if missing:
        raise FinalizeError(f"run is missing scheduler jobs for samples: {missing}")
    unsuccessful = [
        {
            "sample_id": sample_id,
            "sample_attempt": latest_by_sample[sample_id].sample_attempt,
            "status": latest_by_sample[sample_id].status,
        }
        for sample_id in expected_sample_ids
        if latest_by_sample[sample_id].status != "succeeded"
    ]
    if unsuccessful:
        raise FinalizeError(f"run has unsuccessful latest sample attempts: {unsuccessful}")


__all__ = [
    "AttemptManifest",
    "AttemptUnhealthy",
    "AttemptValidation",
    "AttemptValidationError",
    "FinalizeError",
    "HealthCheck",
    "build_attempt_manifest",
    "check_attempt_health",
    "reason_for",
    "sha256_file",
    "temporal_record_is_valid",
    "validate_sample_attempt",
    "validate_scheduler_success",
]
