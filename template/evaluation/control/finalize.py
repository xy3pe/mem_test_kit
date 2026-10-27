"""Attempt manifest, artifact validation, health checks, and run final gate."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

import httpx

from ..metrics.run_summary import summarize_run
from ..storage.artifact_store import ArtifactStore
from ..storage.canonical_artifacts import (
    freeze_canonical_artifacts,
    write_final_hashes,
)
from ..storage.run_store import RunStore
from .run_status import verify_completed_run


class FinalizeError(RuntimeError):
    """An attempt or run cannot be accepted into the formal result set."""


class AttemptValidationError(FinalizeError):
    """An attempt violates its formal sample contract."""


class AttemptUnhealthy(FinalizeError):
    """Retrieval infrastructure failed during an otherwise completed attempt."""


_EXPLICIT_DEGRADATION = re.compile(
    r"Retriever\.recall degraded:.*channel=(?:vector|keyword)", re.IGNORECASE
)
_FAILURE_LEVEL = re.compile(
    r"(?:^|[\s\[|])(?:WARNING|ERROR|CRITICAL)(?:[\s\]|:]|$)"
)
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


@dataclass(frozen=True)
class AttemptManifest:
    path: Path
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class HealthCheck:
    healthy: bool
    audit_path: Path
    matches: tuple[Mapping[str, object], ...]


@dataclass(frozen=True)
class AttemptValidation:
    result_path: Path
    attempt_dir: Path
    manifest: Mapping[str, Any]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _required_files(attempt_dir: Path) -> tuple[Path, ...]:
    paths = tuple(attempt_dir / relative for relative in _REQUIRED_ATTEMPT_FILES)
    for path in paths:
        if not path.is_file() or path.stat().st_size <= 0:
            raise FinalizeError(f"missing required attempt artifact: {path}")
    return paths


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def build_attempt_manifest(attempt_dir: str | Path) -> AttemptManifest:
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
    successful_categories = Counter(
        str(row.get("category", "")) for row in success_rows
    )
    successful_logical_calls = {
        str(row.get("correlation_id", "")) for row in success_rows
    }
    payload = {
        "schema_version": 1,
        "query_id": result.get("cases", [{}])[0].get("query_id", ""),
        "api_audit_rows": len(api_rows),
        "api_categories": dict(sorted(categories.items())),
        "api_statuses": dict(sorted(statuses.items())),
        "api_failure_classes": dict(sorted(failure_classes.items())),
        "successful_logical_calls": len(successful_logical_calls) - (
            1 if "" in successful_logical_calls else 0
        ),
        "successful_logical_calls_by_category": dict(
            sorted(successful_categories.items())
        ),
        "pre_dedup_candidate_count": artifact_manifest.get(
            "pre_dedup_candidate_count"
        ),
        "pre_dedup_memory_unit_count": artifact_manifest.get(
            "pre_dedup_memory_unit_count"
        ),
        "persisted_memory_unit_count": artifact_manifest.get(
            "persisted_memory_unit_count"
        ),
        "storage_recall_call_count": artifact_manifest.get(
            "storage_recall_call_count"
        ),
        "files": {
            str(path.relative_to(attempt)): {
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
            }
            for path in required
        },
    }
    path = attempt / "attempt_manifest.json"
    _write_json(path, payload)
    return AttemptManifest(path=path, payload=payload)


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def temporal_record_is_valid(record: Mapping[str, Any]) -> bool:
    count = record.get("context_count")
    dates = record.get("context_dates")
    message_dates = record.get("context_message_dates")
    event_dates = record.get("context_event_dates")
    retrieval_ranks = record.get("context_retrieval_ranks")
    if not isinstance(count, int) or count <= 0:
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
        [_parse_time(value) for value in message_dates]
    except (TypeError, ValueError):
        return False
    return retrieval_ranks == list(range(1, count + 1))


def reason_for(line: str) -> str | None:
    if _EXPLICIT_DEGRADATION.search(line):
        return "retriever_channel_degraded"
    vector_match = _VECTOR_FAILURE.search(line)
    if vector_match and _FAILURE_LEVEL.search(line[: vector_match.start()]):
        return "vector_index_builder_error"
    embed_match = _EMBED_FAILURE.search(line)
    if embed_match and _FAILURE_LEVEL.search(line[: embed_match.start()]):
        return "embedder_error"
    backend_match = _KNOWN_BACKEND_FAILURE.search(line)
    if backend_match and (
        _FAILURE_LEVEL.search(line[: backend_match.start()])
        or line.startswith("Traceback")
    ):
        return "backend_query_error"
    return None


def check_attempt_health(
    run_log: str | Path,
    audit_path: str | Path,
) -> HealthCheck:
    log = Path(run_log)
    audit = Path(audit_path)
    matches: list[dict[str, object]] = []
    if log.exists():
        for lineno, line in enumerate(
            log.read_text(encoding="utf-8", errors="replace").splitlines(),
            start=1,
        ):
            reason = reason_for(line)
            if reason:
                matches.append(
                    {"line": lineno, "reason": reason, "text": line[:500]}
                )
    payload = {"healthy": not matches, "log": str(log), "matches": matches}
    _write_json(audit, payload)
    result = HealthCheck(
        healthy=not matches,
        audit_path=audit,
        matches=tuple(matches),
    )
    if matches:
        raise AttemptUnhealthy(
            f"retrieval health check failed with {len(matches)} match(es)"
        )
    return result


def _metric_value(payload: Mapping[str, Any], name: str) -> float | None:
    metric = (payload.get("metrics") or {}).get(name, {})
    value = metric.get("value") if isinstance(metric, Mapping) else None
    return value if isinstance(value, (int, float)) else None


def _reasoning_effort_matches(
    protocol: Mapping[str, Any], qa_success_rows: list[Mapping[str, Any]]
) -> bool:
    expected = {
        "answer": protocol.get("answer_reasoning_effort"),
        "judge": protocol.get("judge_reasoning_effort"),
    }
    if not all(
        _reasoning_effort_configuration_valid(protocol, f"{category}_reasoning_effort")
        for category in expected
    ):
        return False
    return all(
        row.get("reasoning_effort") == expected.get(str(row.get("category", "")))
        for row in qa_success_rows
    )


def _reasoning_effort_configuration_valid(
    protocol: Mapping[str, Any], key: str
) -> bool:
    if key not in protocol:
        return False
    value = protocol[key]
    return value is None or (isinstance(value, str) and bool(value))


def validate_sample_attempt(
    result_path: str | Path,
    attempt_dir: str | Path,
) -> AttemptValidation:
    result_file = Path(result_path)
    attempt = Path(attempt_dir)
    manifest_path = attempt / "attempt_manifest.json"
    if not manifest_path.is_file():
        raise FinalizeError(f"missing attempt manifest: {manifest_path}")
    payload = _read_json(result_file)
    protocol = payload.get("evaluation_protocol", {})
    records = payload.get("qa_records", [])
    record = records[0] if isinstance(records, list) and len(records) == 1 else {}
    cutoffs = record.get("cutoffs", {}) if isinstance(record, Mapping) else {}
    cases = payload.get("cases", [])
    retrieval_e2e_ms = (
        cases[0].get("memory_retrieval_e2e_wall_ms")
        if isinstance(cases, list) and len(cases) == 1
        else None
    )
    storage_recall_ms = (
        cases[0].get("storage_recall_wall_ms")
        if isinstance(cases, list) and len(cases) == 1
        else None
    )
    retrieval_e2e_metric = _metric_value(
        payload, "memory_retrieval_e2e_wall_ms.avg"
    )
    storage_recall_metric = _metric_value(
        payload, "storage_recall_wall_ms.avg"
    )
    attempt_manifest = _read_json(manifest_path)
    api_path = attempt / "api_audit.jsonl"
    api_rows = [
        json.loads(line)
        for line in api_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    qa_success_rows = [
        row
        for row in api_rows
        if row.get("status") == "success"
        and row.get("category") in {"answer", "judge"}
    ]
    qa_categories = [str(row.get("category", "")) for row in qa_success_rows]
    qa_correlation_ids = {
        str(row.get("correlation_id", "")) for row in qa_success_rows
    }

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
        retrieval_query.get("observation", {})
        if isinstance(retrieval_query, Mapping)
        else {}
    )
    manifest_hashes_valid = all(
        (attempt / relative).is_file()
        and sha256_file(attempt / relative) == info.get("sha256")
        for relative, info in attempt_manifest.get("files", {}).items()
    )
    token_limit_enabled = protocol.get("llm_token_limit_enabled")
    answer_max_tokens = protocol.get("answer_max_tokens")
    judge_max_tokens = protocol.get("judge_max_tokens")
    expected_answer_max_tokens = (
        answer_max_tokens if token_limit_enabled else None
    )
    expected_judge_max_tokens = judge_max_tokens if token_limit_enabled else None

    checks = {
        "dataset": payload.get("dataset") == "longmemeval",
        "one_query": payload.get("n_queries") == 1,
        "one_case": isinstance(cases, list) and len(cases) == 1,
        "retrieval_e2e_positive": isinstance(retrieval_e2e_ms, (int, float))
        and retrieval_e2e_ms > 0,
        "storage_recall_positive": isinstance(storage_recall_ms, (int, float))
        and storage_recall_ms > 0,
        "retrieval_not_faster_than_backend": isinstance(
            retrieval_e2e_ms, (int, float)
        )
        and isinstance(storage_recall_ms, (int, float))
        and retrieval_e2e_ms >= storage_recall_ms,
        "retrieval_e2e_metric": isinstance(retrieval_e2e_metric, (int, float))
        and retrieval_e2e_metric > 0,
        "storage_recall_metric": isinstance(storage_recall_metric, (int, float))
        and storage_recall_metric > 0,
        "one_qa_record": isinstance(records, list) and len(records) == 1,
        "model_answer": bool(str(record.get("model_answer", "")).strip()),
        "judge_parsed": isinstance(record.get("judge_parsed"), bool),
        "cutoffs": set(cutoffs) == {"10", "20", "50"},
        "cutoff_answers": all(
            bool(str(value.get("model_answer", "")).strip())
            for value in cutoffs.values()
        ),
        "cutoff_judge_parsed": all(
            isinstance(value.get("judge_parsed"), bool)
            for value in cutoffs.values()
        ),
        "cutoff_temporal": all(
            temporal_record_is_valid(value) for value in cutoffs.values()
        ),
        "cutoff_contents": all(
            isinstance(value.get("context_contents"), list)
            and len(value["context_contents"]) == value.get("context_count")
            and sum(len(item) for item in value["context_contents"])
            == value.get("context_chars")
            for value in cutoffs.values()
        ),
        "temporal": temporal_record_is_valid(record),
        "protocol_version": protocol.get("version") == "0804",
        "context_mode": protocol.get("context_mode") == "full_haystack",
        "granularity": protocol.get("granularity") == "dialogue_turn",
        "dialogue_turn_max_chars": protocol.get("dialogue_turn_max_chars")
        == 4096,
        "oversized_dialogue_turn": protocol.get("oversized_dialogue_turn")
        == "sentence_fallback_with_bounded_prior_context",
        "extraction_fidelity_mode": protocol.get("extraction_fidelity_mode")
        is False,
        "retain_source": protocol.get("retain_source") is False,
        "chunk_size": protocol.get("chunk_size") == 1024,
        "recall_top_k": protocol.get("recall_top_k") == 200,
        "answer_cutoffs": protocol.get("answer_cutoffs") == [50, 10, 20],
        "infer": protocol.get("infer") is True,
        "raw_fallback": protocol.get("raw_fallback") is False,
        "raw_always": protocol.get("raw_always") is False,
        "answer_prompt_profile": protocol.get("answer_prompt_profile")
        == "mem0_longmemeval",
        "answer_prompt_sha256": protocol.get("answer_prompt_sha256")
        == "59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf",
        "answer_temperature": protocol.get("answer_temperature") == 0.0,
        "judge_max_tokens": protocol.get("judge_max_tokens") == 4096,
        "judge_prompt_profile": protocol.get("judge_prompt_profile")
        == "mem0_longmemeval",
        "artifact_schema": protocol.get("artifact_schema")
        == "longmemeval_lossless_evidence_v1",
        "llm_token_limit_disabled": protocol.get("llm_token_limit_enabled")
        is False,
        "answer_reasoning_effort": _reasoning_effort_configuration_valid(
            protocol, "answer_reasoning_effort"
        ),
        "judge_reasoning_effort": _reasoning_effort_configuration_valid(
            protocol, "judge_reasoning_effort"
        ),
        "stage_contract": protocol.get("model_access_stage_contract")
        == "explicit_v1",
        "candidate_count": pre_dedup.get("candidate_count", 0) > 0,
        "pre_dedup_unit_count": pre_dedup.get("memory_unit_count", 0) > 0,
        "pre_dedup_calls": len(pre_dedup.get("calls", [])) > 0,
        "persisted_count": persisted.get("count", 0) > 0,
        "persisted_units": persisted.get("count")
        == len(persisted.get("memory_units", [])),
        "one_retrieval_query": len(retrieval.get("queries", [])) == 1,
        "storage_recall_calls": retrieval_observation.get("storage_recall_call_count")
        == 1,
        "storage_recall_wall": retrieval_observation.get("storage_recall_wall_ms", 0)
        > 0,
        "retrieval_e2e_wall": retrieval_observation.get("public_wall_ms", 0) > 0,
        "artifact_storage_recall_calls": artifact_manifest.get(
            "storage_recall_call_count"
        )
        == 1,
        "api_rows": len(api_rows) >= 6,
        "qa_success_rows": len(qa_success_rows) == 6,
        "qa_correlation_ids": len(qa_correlation_ids) == 6
        and "" not in qa_correlation_ids,
        "answer_count": qa_categories.count("answer") == 3,
        "judge_count": qa_categories.count("judge") == 3,
        "nonempty_qa": all(
            row.get("empty_response") is False for row in qa_success_rows
        ),
        "max_tokens": all(
            row.get("max_tokens")
            == (
                expected_answer_max_tokens
                if row.get("category") == "answer"
                else expected_judge_max_tokens
            )
            for row in qa_success_rows
        ),
        "reasoning_effort": _reasoning_effort_matches(protocol, qa_success_rows),
        "query_id": bool(attempt_manifest.get("query_id")),
        "manifest_file_count": len(attempt_manifest.get("files", {})) == 6,
        "manifest_hashes": manifest_hashes_valid,
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise AttemptValidationError(
            "attempt validation failed: " + ", ".join(failed)
        )
    return AttemptValidation(
        result_path=result_file,
        attempt_dir=attempt,
        manifest=attempt_manifest,
    )


def _validate_scheduler_success(
    store: RunStore,
    run_id: str,
    expected_sample_ids: tuple[int, ...],
    *,
    snapshot=None,
) -> None:
    """Require each sample's latest attempt to be successful.

    Historic failed attempts are audit records, not run-wide failures, after a
    later attempt succeeds.
    """

    snapshot = snapshot or store.scheduler_snapshot(run_id)
    if not snapshot.terminal:
        raise FinalizeError(
            "run scheduler is not terminal: "
            f"state={snapshot.schedule.state} queued={snapshot.queued} "
            f"running={snapshot.running}"
        )
    latest_by_sample: dict[int, Any] = {}
    for job in store.list_scheduler_jobs(run_id):
        if job.kind != "longmemeval.sample":
            continue
        previous = latest_by_sample.get(job.sample_id)
        if previous is None or job.sample_attempt > previous.sample_attempt:
            latest_by_sample[job.sample_id] = job
    missing = [
        sample_id
        for sample_id in expected_sample_ids
        if sample_id not in latest_by_sample
    ]
    if missing:
        raise FinalizeError(
            f"run is missing scheduler jobs for samples: {missing}"
        )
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
        raise FinalizeError(
            f"run has unsuccessful latest sample attempts: {unsuccessful}"
        )


def finalize_run(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    expected_sample_ids: tuple[int, ...],
) -> Mapping[str, Any]:
    """Close a terminal run only when every expected sample is accepted."""

    snapshot = store.scheduler_snapshot(run_id)
    if not snapshot.terminal:
        raise FinalizeError(
            "run scheduler is not terminal: "
            f"state={snapshot.schedule.state} queued={snapshot.queued} "
            f"running={snapshot.running}"
        )
    expected = tuple(sorted(set(expected_sample_ids)))
    _validate_scheduler_success(store, run_id, expected, snapshot=snapshot)
    succeeded = {
        task.sample_id
        for task in store.list_tasks(run_id, "succeeded")
        if task.kind == "longmemeval.sample"
    }
    missing = tuple(sample_id for sample_id in expected if sample_id not in succeeded)
    if missing:
        raise FinalizeError(f"completed run is missing samples: {list(missing)}")
    for sample_id in expected:
        candidates = [
            task
            for task in store.list_tasks(run_id, "succeeded")
            if task.kind == "longmemeval.sample" and task.sample_id == sample_id
        ]
        if len(candidates) != 1:
            raise FinalizeError(
                f"sample {sample_id} has {len(candidates)} accepted attempts"
            )
        state = next(
            (
                item
                for item in store.list_stage_states(run_id)
                if item.sample_id == sample_id
                and item.sample_attempt == candidates[0].sample_attempt
                and item.stage_name == "sample.finalize"
            ),
            None,
        )
        if state is None or state.result is None or len(state.result.artifacts) != 1:
            raise FinalizeError(
                f"sample {sample_id} has no canonical finalize artifact"
            )
        artifacts.read_json(state.result.artifacts[0])
    store.set_run_status(run_id, "completed")
    return {
        "run_id": run_id,
        "samples": len(expected),
        "state": "completed",
        "job_statuses": {
            "queued": snapshot.queued,
            "running": snapshot.running,
            "succeeded": snapshot.succeeded,
            "failed": snapshot.failed,
            "blocked": snapshot.blocked,
            "cancelled": snapshot.cancelled,
        },
    }


def _scheduler_status_payload(snapshot) -> dict[str, Any]:
    return {
        "run_id": snapshot.schedule.run_id,
        "schedule": asdict(snapshot.schedule),
        "terminal": snapshot.terminal,
        "queued": snapshot.queued,
        "running": snapshot.running,
        "succeeded": snapshot.succeeded,
        "failed": snapshot.failed,
        "blocked": snapshot.blocked,
        "cancelled": snapshot.cancelled,
    }


def wait_for_scheduler_terminal(
    store: RunStore,
    run_id: str,
    experiment_root: str | Path,
    *,
    poll_seconds: float = 60.0,
):
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive")
    runtime = Path(experiment_root) / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    log_path = runtime / "finalizer.log"
    while True:
        recovered = store.recover_expired_scheduler_jobs(run_id)
        _write_json(
            runtime / "scheduler_recover.json",
            {"recovered": recovered},
        )
        snapshot = store.scheduler_snapshot(run_id)
        payload = _scheduler_status_payload(snapshot)
        _write_json(runtime / "scheduler_status.json", payload)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"{datetime.now().astimezone().isoformat()} "
                f"terminal={str(snapshot.terminal).lower()} "
                f"state={snapshot.schedule.state} queued={snapshot.queued} "
                f"running={snapshot.running} succeeded={snapshot.succeeded} "
                f"failed={snapshot.failed} blocked={snapshot.blocked} "
                f"cancelled={snapshot.cancelled}\n"
            )
        if snapshot.terminal:
            return snapshot
        time.sleep(poll_seconds)


def _strict_summary(summary: Mapping[str, Any], expected: int) -> None:
    if (
        summary.get("valid") != expected
        or summary.get("failed")
        or summary.get("blocked")
        or summary.get("invalid")
        or summary.get("missing")
    ):
        raise FinalizeError(
            "stage summary is not strictly complete: "
            f"valid={summary.get('valid')} expected={expected} "
            f"failed={len(summary.get('failed') or [])} "
            f"blocked={len(summary.get('blocked') or [])} "
            f"invalid={len(summary.get('invalid') or [])} "
            f"missing={len(summary.get('missing') or [])}"
        )


def _cache_is_complete(payload: Mapping[str, Any]) -> bool:
    cache = payload.get("cache") or {}
    return (
        cache.get("mode") == "read-write-required"
        and cache.get("required") is True
        and cache.get("complete") is True
        and int(cache.get("pending_writes") or 0) == 0
        and int(cache.get("read_errors") or 0) == 0
        and int(cache.get("write_dropped") or 0) == 0
        and int(cache.get("write_errors") or 0) == 0
        and cache.get("balanced") is True
    )


def capture_gateway_metrics(
    metrics_url: str,
    token: str,
    output_path: str | Path,
) -> Mapping[str, Any]:
    response = httpx.get(
        metrics_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=5.0,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("gateway metrics must be a JSON object")
    _write_json(output_path, payload)
    return payload


def require_complete_response_cache(
    metrics_url: str,
    token: str,
    output_path: str | Path,
    *,
    wait_seconds: float = 300.0,
    poll_seconds: float = 5.0,
) -> Mapping[str, Any]:
    if wait_seconds <= 0 or poll_seconds <= 0:
        raise ValueError("cache wait and poll intervals must be positive")
    deadline = time.monotonic() + wait_seconds
    last: Mapping[str, Any] = {}
    while True:
        try:
            response = httpx.get(
                metrics_url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=5.0,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("cache metrics must be a JSON object")
            last = payload
            _write_json(output_path, payload)
            if _cache_is_complete(payload):
                return payload
        except (httpx.HTTPError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise FinalizeError(
                "required response cache is not complete: "
                f"{last}"
            )
        time.sleep(poll_seconds)


def _update_nightly_state(
    path: str | Path | None,
    *,
    status: str,
    run_id: str,
    commit: str,
    deployment: str,
    experiment_root: str | Path,
    workers: int,
) -> None:
    if path is None:
        return
    state_path = Path(path)
    previous: dict[str, Any] = {}
    if state_path.is_file():
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            previous = loaded
    previous.update(
        {
            "updated_at": datetime.now().astimezone().isoformat(),
            "status": status,
            "commit": commit,
            "deploy": deployment,
            "result": str(Path(experiment_root).resolve()),
            "scheduler_max_workers": workers,
            "run_id": run_id,
            "attempt_id": int(os.getenv("ATTEMPT_ID", "1")),
            "attempt_kind": os.getenv("ATTEMPT_KIND", ""),
            "run_date": os.getenv("RUN_DATE", ""),
            "run_label": os.getenv("RUN_LABEL", ""),
            "kit_commit": os.getenv("KIT_COMMIT", ""),
            "sut_commit": os.getenv("SUT_COMMIT", commit),
            "release_contract_sha256": os.getenv(
                "RELEASE_CONTRACT_SHA256", ""
            ),
            "method_fingerprint": os.getenv("METHOD_FINGERPRINT", ""),
            "runtime_deployment_id": os.getenv(
                "RUNTIME_DEPLOYMENT_ID", ""
            ),
            "llm_policy_revision": os.getenv(
                "LLM_POLICY_REVISION", ""
            ),
            "embedding_policy_revision": os.getenv(
                "EMBEDDING_POLICY_REVISION", ""
            ),
            "identity_file": os.getenv("IDENTITY_FILE", ""),
        }
    )
    _write_json(state_path, previous)


def _stop_runtime_processes(experiment_root: str | Path) -> None:
    import signal

    runtime = Path(experiment_root) / "runtime"
    for name in (
        "llm_gateway.pid",
        "embedding_gateway.pid",
        "redis.pid",
    ):
        path = runtime / name
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            continue


def finalize_experiment(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    expected_sample_ids: tuple[int, ...],
    *,
    experiment_root: str | Path,
    dataset_path: str | Path,
    state_path: str | Path | None = None,
    commit: str,
    deployment: str,
    workers: int,
    llm_metrics_url: str = "",
    llm_metrics_token: str = "",
    embedding_metrics_url: str = "",
    embedding_metrics_token: str = "",
    cache_metrics_url: str = "",
    cache_metrics_token: str = "",
    required_cache_mode: str = "",
    auto_publish: bool = False,
    publish_script: str | Path | None = None,
    poll_seconds: float = 60.0,
    cache_wait_seconds: float = 300.0,
) -> Mapping[str, Any]:
    exp = Path(experiment_root)
    runtime = exp / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "finalizer.pid").write_text(
        f"{os.getpid()}\n", encoding="ascii"
    )
    try:
        snapshot = wait_for_scheduler_terminal(
            store, run_id, exp, poll_seconds=poll_seconds
        )
        expected = tuple(sorted(set(expected_sample_ids)))
        _validate_scheduler_success(
            store, run_id, expected, snapshot=snapshot
        )
        summary = summarize_run(
            exp, dataset_path, expected_sample_ids, run_id
        )
        _strict_summary(summary, len(expected))
        verification = verify_completed_run(
            store, artifacts, run_id, expected_sample_ids
        )
        _write_json(runtime / "run_store_verification.json", verification)
        if verification.get("ok") is not True:
            raise FinalizeError("RunStore verification failed")
        metric_errors: dict[str, str] = {}
        for name, url, token, output in (
            (
                "llm",
                llm_metrics_url,
                llm_metrics_token,
                runtime / "llm_gateway_metrics.json",
            ),
            (
                "embedding",
                embedding_metrics_url,
                embedding_metrics_token,
                runtime / "embedding_gateway_metrics.json",
            ),
        ):
            if not url:
                continue
            try:
                capture_gateway_metrics(url, token, output)
            except (httpx.HTTPError, ValueError) as exc:
                if name == "llm" and required_cache_mode == "read-write-required":
                    raise FinalizeError(
                        f"required LLM gateway metrics unavailable: {exc}"
                    ) from exc
                metric_errors[name] = str(exc)
        if metric_errors:
            _write_json(runtime / "gateway_metrics_errors.json", metric_errors)
        if required_cache_mode == "read-write-required":
            if not cache_metrics_url:
                raise FinalizeError(
                    "required response cache has no metrics endpoint"
                )
            require_complete_response_cache(
                cache_metrics_url,
                cache_metrics_token,
                runtime / "llm_gateway_metrics.json",
                wait_seconds=cache_wait_seconds,
            )

        canonical = freeze_canonical_artifacts(
            exp, expected_sample_ids
        )
        finalized = dict(
            finalize_run(
                store, artifacts, run_id, expected_sample_ids
            )
        )
        finalized["canonical_samples"] = canonical["canonical_samples"]

        hashes = write_final_hashes(
            exp,
            (
                "runtime/stage_summary.json",
                "runtime/manifest.txt",
                "runtime/code_hashes.txt",
                "runtime/canonical_artifact_manifest.json",
            ),
        )
        finalized["final_hashes"] = hashes
        _update_nightly_state(
            state_path,
            status="complete",
            run_id=run_id,
            commit=commit,
            deployment=deployment,
            experiment_root=exp,
            workers=workers,
        )
        (exp / "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE").touch()
        (exp / "EXPERIMENT_COMPLETE").touch()
        (exp / "EXPERIMENT_FAILED").unlink(missing_ok=True)
        _write_json(runtime / "scheduler_finalize.json", finalized)
        if auto_publish:
            if publish_script is None or not Path(publish_script).is_file():
                (runtime / "GITCODE_PUBLISH_FAILED").touch()
            else:
                with (runtime / "gitcode_publish.log").open(
                    "w", encoding="utf-8"
                ) as handle:
                    completed = subprocess.run(
                        [str(publish_script), str(exp)],
                        stdout=handle,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
                if completed.returncode != 0:
                    (runtime / "GITCODE_PUBLISH_FAILED").touch()
        return finalized
    except Exception:
        (exp / "EXPERIMENT_FAILED").touch()
        try:
            store.set_run_status(run_id, "failed")
        except Exception:
            pass
        try:
            _update_nightly_state(
                state_path,
                status="failed",
                run_id=run_id,
                commit=commit,
                deployment=deployment,
                experiment_root=exp,
                workers=workers,
            )
        except Exception:
            pass
        raise
    finally:
        _stop_runtime_processes(exp)


__all__ = [
    "AttemptManifest",
    "AttemptUnhealthy",
    "AttemptValidation",
    "AttemptValidationError",
    "FinalizeError",
    "HealthCheck",
    "build_attempt_manifest",
    "capture_gateway_metrics",
    "check_attempt_health",
    "finalize_run",
    "finalize_experiment",
    "reason_for",
    "require_complete_response_cache",
    "sha256_file",
    "temporal_record_is_valid",
    "validate_sample_attempt",
    "wait_for_scheduler_terminal",
]
