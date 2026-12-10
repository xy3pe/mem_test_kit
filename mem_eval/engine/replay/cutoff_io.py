"""Data models, artifact IO, validation, manifests, and summaries for QA cutoff replay."""

from __future__ import annotations

import json
import os
import threading
import traceback
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.benchmark import QueryCase
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher.freeze import evaluation_from_mapping
from mem_eval.engine.launcher.manifest import query_result_path
from mem_eval.metrics.evaluation_report import QueryEvaluation, summarize_primary_scores
from mem_eval.metrics.run_summary import distribution
from mem_eval.model_access.llm_adapter import LLMAdapter
from mem_eval.model_access.task_protocol_runner import ProtocolExecution
from mem_eval.sut.observer import snapshot_value


class QACutoffReplayError(RuntimeError):
    """A source run cannot be replayed without changing its semantics."""


@dataclass(frozen=True)
class ReplayRetrievalSnapshot:
    """Validated per-cutoff retrieval snapshot loaded from a canonical run."""

    cutoff: int
    ranked_unit_ids: tuple[str, ...]
    contents: tuple[str, ...]
    events_by_item: tuple[tuple[str, ...], ...]
    context_session_ids: tuple[tuple[str, ...], ...]
    provenance_status: str
    source_retrieval_sha256: str
    memory_retrieval_e2e_wall_ms: float
    storage_recall_wall_ms: float | None


@dataclass(frozen=True)
class ReplayCase:
    """Frozen query and stored retrieval state to replay through Answer/Judge."""

    source_run_id: str
    query: QueryCase
    source_id: str
    context_profile_id: str
    ranked_unit_ids: tuple[str, ...]
    contents: tuple[str, ...]
    context_session_ids: tuple[tuple[str, ...], ...]
    key2ids: Mapping[str, list[str]]
    key_sessions: Mapping[str, list[str]]
    source_query_execution_sha256: str
    source_history_build_sha256: str
    source_memory_retrieval_e2e_wall_ms: float
    source_storage_recall_wall_ms: float
    retrieval_snapshots: Mapping[int, ReplayRetrievalSnapshot] = field(default_factory=dict)
    events_by_item: tuple[tuple[str, ...], ...] | None = None
    feature_arm: str = "baseline"


@dataclass(frozen=True)
class RankedReplaySource:
    """Loaded v3 ranked-snapshot replay cases, missing query map, and evidence digest."""

    cases: tuple[ReplayCase, ...]
    missing: Mapping[str, tuple[str, ...]]
    evidence_sha256: str


@dataclass(frozen=True)
class ReplayCaseExecution:
    """Single-query replay evaluation, raw protocol execution, and source hash."""

    evaluation: QueryEvaluation
    execution: ProtocolExecution
    source_retrieval_sha256: str


@dataclass(frozen=True)
class QACutoffReplayOutcome:
    """Per-cutoff evaluations, task counts, and emitted reports from a replay run."""

    evaluations: Mapping[int, tuple[QueryEvaluation, ...]]
    completed: Mapping[int, int]
    skipped: Mapping[int, int]
    failed: Mapping[int, int]
    reports: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not any(self.failed.values())


@dataclass(frozen=True)
class QACutoffReplayRequest:
    """Typed parameter bundle for ``run_qa_cutoff_replay``."""

    cases: Sequence[ReplayCase]
    cutoffs: Sequence[int]
    output_root: str | Path
    answer_adapter: LLMAdapter
    judge_adapter: LLMAdapter
    workers: int
    task_attempts: int = 3
    query_ids: Sequence[str] = ()
    allow_partial_report: bool = False


@dataclass(frozen=True)
class CompletedResultLookup:
    """Expected identity bindings when checking whether a replay result can be skipped."""

    cutoff: int
    query_id: str
    qa_prompt_profile_id: str
    source_retrieval_sha256: str


@dataclass(frozen=True)
class TaskErrorRecord:
    """Structured failure details appended to ``task-errors.jsonl``."""

    source_run_id: str
    query_id: str
    cutoff: int
    attempt: int
    exc: BaseException


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def read_replay_json(path: Path) -> Mapping[str, Any]:
    """Read a JSON object artifact or raise ``QACutoffReplayError``."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QACutoffReplayError(f"cannot read JSON artifact: {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise QACutoffReplayError(f"expected JSON object: {path}")
    return payload


def write_replay_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write a snapshot-normalized JSON object with fsync."""
    atomic_write_json(path, snapshot_value(payload), indent=2, sort_keys=False)


def validate_source_run(
    source_result: Path,
    *,
    allow_failed_source: bool = False,
) -> Mapping[str, Any]:
    """Validate terminal completion markers and report status counts of a source run."""
    complete = (source_result / "EXPERIMENT_COMPLETE").is_file()
    failed = (source_result / "EXPERIMENT_FAILED").is_file()
    if complete and failed:
        raise QACutoffReplayError("source run has conflicting terminal markers")
    if not complete and not (allow_failed_source and failed):
        raise QACutoffReplayError(
            f"source run is not complete: {source_result / 'EXPERIMENT_COMPLETE'}"
        )
    report = read_replay_json(source_result / "report.json")
    if report.get("report_kind") != "canonical_memory_evaluation":
        raise QACutoffReplayError("source report kind is not canonical_memory_evaluation")
    query_count = report.get("query_count")
    status_counts = report.get("status_counts")
    if not _is_strict_int(query_count) or query_count <= 0:
        raise QACutoffReplayError(f"source report has invalid status counts: {status_counts!r}")
    if not isinstance(status_counts, Mapping):
        raise QACutoffReplayError(f"source report has invalid status counts: {status_counts!r}")
    total_statuses = sum(val for val in status_counts.values() if _is_strict_int(val))
    if total_statuses != query_count:
        raise QACutoffReplayError(f"source report has invalid status counts: {status_counts!r}")
    if complete and status_counts != {"succeeded": query_count}:
        raise QACutoffReplayError(f"source report is not fully successful: {status_counts!r}")
    if failed and status_counts.get("failed", 0) <= 0:
        raise QACutoffReplayError("failed source report has no failed query")
    return report


def load_histories(artifact_root: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    """Load schema-v2/v3 history build artifacts indexed by ``history_id``."""
    result: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((artifact_root / "canonical/history-builds").glob("*.json")):
        payload = read_replay_json(path)
        history_id = str(payload.get("history_id", "")).strip()
        if payload.get("schema_version") not in {2, 3}:
            raise QACutoffReplayError(f"history artifact schema is not v2/v3: {path}")
        if not history_id or history_id in result:
            raise QACutoffReplayError(
                f"history artifact id is missing or duplicated: {history_id!r}"
            )
        result[history_id] = (path, payload)
    return result


def load_queries(artifact_root: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    """Load schema-v2 query artifacts indexed by ``query_id``."""
    result: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((artifact_root / "canonical/queries").glob("*.json")):
        payload = read_replay_json(path)
        raw_query = payload.get("query")
        if payload.get("schema_version") != 2:
            raise QACutoffReplayError(f"query artifact schema is not v2: {path}")
        if not isinstance(raw_query, Mapping):
            raise QACutoffReplayError(f"query artifact has no query object: {path}")
        query_id = str(raw_query.get("query_id", "")).strip()
        if not query_id or query_id in result:
            raise QACutoffReplayError(f"query artifact id is missing or duplicated: {query_id!r}")
        result[query_id] = (path, payload)
    return result


def load_executions(source: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    """Load schema-v4 worker query execution records indexed by ``query_id``."""
    result: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    worker_dir = source / "canonical-worker/query_eval"
    for path in sorted(worker_dir.glob("*/query_execution.json")):
        payload = read_replay_json(path)
        query_id = str(payload.get("query_id", "")).strip()
        if payload.get("schema_version") != 4:
            raise QACutoffReplayError(f"query execution schema is not v4: {path}")
        if not query_id or query_id in result:
            raise QACutoffReplayError(f"query execution id is missing or duplicated: {query_id!r}")
        result[query_id] = (path, payload)
    return result


def source_run_id(report: Mapping[str, Any], source: Path) -> str:
    """Resolve source run identifier from report campaign metadata or directory name."""
    campaign = report.get("campaign")
    if isinstance(campaign, Mapping):
        value = str(campaign.get("run_id", "")).strip()
        if value:
            return value
    return source.name


def result_path(output_root: Path, cutoff: int, query_id: str) -> Path:
    """Return canonical per-(cutoff, query) result artifact path inside ``output_root``."""
    name = Path(query_result_path(query_id)).name
    return output_root / f"top{cutoff}" / "artifacts/canonical/query-results" / name


def completed_result(
    path: Path,
    lookup: CompletedResultLookup,
) -> Mapping[str, Any] | None:
    """Return an existing completed replay result payload if all bindings match."""
    if not path.is_file():
        return None
    try:
        payload = read_replay_json(path)
    except QACutoffReplayError:
        return None
    if payload.get("schema_version") != 2:
        return None
    evaluation = payload.get("evaluation")
    if not isinstance(evaluation, Mapping):
        return None
    eval_matches = (
        str(evaluation.get("query_id", "")) == lookup.query_id
        and int(evaluation.get("top_k", 0)) == lookup.cutoff
        and str(evaluation.get("status", "")) == "succeeded"
    )
    if not eval_matches:
        return None
    binding = payload.get("protocol_binding")
    if not isinstance(binding, Mapping):
        return None
    if str(binding.get("qa_prompt_profile_id", "")) != lookup.qa_prompt_profile_id:
        return None
    replay = payload.get("replay")
    if not isinstance(replay, Mapping):
        return None
    if str(replay.get("source_retrieval_sha256", "")) != lookup.source_retrieval_sha256:
        return None
    return payload


def evaluation_from_result(payload: Mapping[str, Any]) -> QueryEvaluation:
    """Reconstruct a ``QueryEvaluation`` from a persisted replay result JSON payload."""
    raw = payload["evaluation"]
    parsed = evaluation_from_mapping(raw)
    metrics = {str(key): float(value) for key, value in raw.get("metrics", {}).items()}
    return replace(parsed, metrics=metrics)


def summarize_cutoff(cutoff: int, evaluations: Sequence[QueryEvaluation]) -> Mapping[str, Any]:
    """Compute per-cutoff summary metrics for ``summary.json``."""
    successful = [item for item in evaluations if item.status == "succeeded"]
    cost_items = [item for item in evaluations if item.usage_observed]
    judge = [
        1.0 if item.judge_passed else 0.0 for item in successful if item.judge_passed is not None
    ]
    cache = Counter(item.cache_status for item in successful)
    latencies = [float(item.latency_ms) for item in successful if item.latency_ms is not None]
    return {
        "top_k": cutoff,
        "query_count": len(evaluations),
        "status_counts": dict(sorted(Counter(item.status for item in evaluations).items())),
        "judge_count": len(judge),
        "judge_pass_count": int(sum(judge)),
        "judge_output_count": sum(
            int(item.metrics.get("judge_output_count", 0.0)) for item in successful
        ),
        "primary_scores": summarize_primary_scores(successful),
        "cache_counts": dict(sorted(cache.items())),
        "observed_cost_query_count": len(cost_items),
        "missing_cost_query_count": len(evaluations) - len(cost_items),
        "prompt_tokens": sum(item.prompt_tokens for item in cost_items),
        "completion_tokens": sum(item.completion_tokens for item in cost_items),
        "total_tokens": sum(item.prompt_tokens + item.completion_tokens for item in cost_items),
        "upstream_requests": sum(item.upstream_requests for item in cost_items),
        "answer_judge_latency_ms": distribution(latencies),
    }


def validate_or_write_prompt_manifest(root: Path, selected_cases: Sequence[ReplayCase]) -> None:
    """Freeze or verify per-query QA prompt profile bindings in ``root``."""
    prompt_profiles: dict[str, dict[str, str]] = {}
    for case in selected_cases:
        source_profiles = prompt_profiles.setdefault(case.source_id, {})
        query_id = case.query.query_id
        profile_id = case.query.evaluation.qa_prompt_profile_id
        previous = source_profiles.get(query_id)
        if previous is not None and previous != profile_id:
            raise QACutoffReplayError(
                f"replay query {query_id!r} has conflicting QA prompt profiles"
            )
        source_profiles[query_id] = profile_id
    manifest_path = root / "qa-prompt-profiles.json"
    if not manifest_path.exists():
        write_replay_json(
            manifest_path,
            {
                "schema_version": 2,
                "profiles_by_source": {
                    sid: dict(sorted(profiles.items()))
                    for sid, profiles in sorted(prompt_profiles.items())
                },
            },
        )
        return
    existing = read_replay_json(manifest_path)
    existing_profiles = existing.get("profiles_by_source")
    if existing.get("schema_version") != 2 or not isinstance(existing_profiles, Mapping):
        raise QACutoffReplayError(
            "replay output directory has an incompatible QA prompt profile manifest"
        )
    for source_id, profiles in prompt_profiles.items():
        frozen = existing_profiles.get(source_id)
        if not isinstance(frozen, Mapping):
            raise QACutoffReplayError(
                "replay output directory contains a different QA prompt profile mapping"
            )
        for query_id, profile_id in profiles.items():
            if frozen.get(query_id) != profile_id:
                raise QACutoffReplayError(
                    "replay output directory contains a different QA prompt profile mapping"
                )


def append_task_error(errors_path: Path, lock: threading.Lock, record: TaskErrorRecord) -> None:
    """Thread-safely append one task failure JSONL row with fsync."""
    row = {
        "timestamp": datetime.now(UTC).isoformat(),
        "source_run_id": record.source_run_id,
        "query_id": record.query_id,
        "cutoff": record.cutoff,
        "attempt": record.attempt,
        "error_type": type(record.exc).__name__,
        "error": str(record.exc)[:4000],
        "traceback": traceback.format_exc()[-12000:],
    }
    encoded = json.dumps(row, ensure_ascii=False) + "\n"
    with lock, errors_path.open("a", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())


def qa_code_hashes() -> dict[str, str]:
    """Compute SHA-256 digests of all QA model-access, LoCoMo source, and judge prompt modules."""
    pkg_root = Path(__file__).resolve().parents[2]
    repo_root = pkg_root.parent
    hashes = {
        str(path.relative_to(repo_root)): sha256_file(path)
        for path in sorted((pkg_root / "model_access").rglob("*.py"))
    }
    for rel in ("benchmark/sources/locomo_refined.py", "metrics/mem0_longmemeval_prompt.py"):
        path = pkg_root / rel
        hashes[str(path.relative_to(repo_root))] = sha256_file(path)
    return hashes


def check_ranked_manifest_identity(output: Path, manifest: dict[str, Any]) -> None:
    """Fail closed if resuming a ranked-snapshot replay directory with altered identity."""
    manifest_path = output / "manifest.json"
    if manifest_path.is_file():
        previous = dict(read_replay_json(manifest_path))
        manifest["created_at"] = previous.get("created_at")
        if json.loads(json.dumps(manifest)) != previous:
            raise ValueError("ranked replay identity changed; use a fresh output directory")
    elif any(output.iterdir()):
        raise ValueError("ranked replay output is nonempty and has no manifest")


__all__ = [
    "CompletedResultLookup",
    "QACutoffReplayError",
    "QACutoffReplayOutcome",
    "QACutoffReplayRequest",
    "RankedReplaySource",
    "ReplayCase",
    "ReplayCaseExecution",
    "ReplayRetrievalSnapshot",
    "TaskErrorRecord",
    "append_task_error",
    "check_ranked_manifest_identity",
    "completed_result",
    "evaluation_from_result",
    "load_executions",
    "load_histories",
    "load_queries",
    "qa_code_hashes",
    "read_replay_json",
    "result_path",
    "source_run_id",
    "summarize_cutoff",
    "validate_or_write_prompt_manifest",
    "validate_source_run",
    "write_replay_json",
]
