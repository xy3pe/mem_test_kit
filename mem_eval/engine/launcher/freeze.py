"""Canonical report building, metrics aggregation, and terminal artifact freezing."""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, atomic_write_text
from mem_eval.common.contracts.benchmark import QueryCase, SelectedBenchmarkBundle, TaskFamily
from mem_eval.common.hashing import sha256_file
from mem_eval.common.timefmt import now_iso
from mem_eval.engine.history_query_scheduler import HistoryQueryWorkerResult
from mem_eval.engine.launcher.manifest import (
    CanonicalLauncherError,
    CanonicalRunIdentity,
    query_manifest_sha256,
    query_result_path,
    selection_digest,
)
from mem_eval.engine.sut_config import load_evaluator_config, load_sut_config
from mem_eval.metrics.add_usage import sum_add_usage
from mem_eval.metrics.evaluation_report import (
    CANONICAL_CUTOFFS,
    QueryEvaluation,
    build_evaluation_report,
    write_evaluation_report,
)
from mem_eval.metrics.run_summary import distribution
from mem_eval.storage.evaluation_jobs import EvaluationJob, EvaluationJobSnapshot
from mem_eval.sut.observer import snapshot_value

_STAGE_INT_FIELDS = (
    "attempts",
    "failures",
    "missing_usage",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "upstream_prompt_tokens",
    "upstream_completion_tokens",
    "upstream_total_tokens",
    "upstream_requests",
)


@dataclass(frozen=True)
class CanonicalRunResult:
    """Terminal execution and report publication summary for a canonical run."""

    jobs: HistoryQueryWorkerResult
    snapshot: EvaluationJobSnapshot
    report_json: str
    report_markdown: str
    complete: bool


@dataclass(frozen=True)
class FreezeRunRequest:
    """Inputs required to freeze metrics, reports, and terminal markers for a run."""

    identity: CanonicalRunIdentity
    selections: Mapping[str, SelectedBenchmarkBundle]
    frozen_manifest_sha256: str
    experiment_root: Path
    artifact_root: Path
    jobs_result: HistoryQueryWorkerResult
    snapshot: EvaluationJobSnapshot
    jobs: Sequence[EvaluationJob]
    reuse_result_root: str = ""
    cutoffs: tuple[int, ...] | None = None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def comparison_cutoffs(
    *,
    default_cutoffs: tuple[int, ...] = CANONICAL_CUTOFFS,
) -> tuple[int, ...]:
    """Resolve active comparison cutoffs from ``CANONICAL_EVALUATOR_CONFIG`` or defaults."""
    path = os.environ.get("CANONICAL_EVALUATOR_CONFIG", "").strip()
    if not path:
        return default_cutoffs
    return load_evaluator_config(path).top_ns


def comparison_identity() -> Mapping[str, Any]:
    """Load frozen SUT + evaluator comparison metadata when comparison configs are active."""
    sut_path = os.environ.get("CANONICAL_SUT_CONFIG", "").strip()
    evaluator_path = os.environ.get("CANONICAL_EVALUATOR_CONFIG", "").strip()
    if not sut_path and not evaluator_path:
        return {}
    if not sut_path or not evaluator_path:
        raise CanonicalLauncherError("SUT and evaluator config must be passed together")
    sut = load_sut_config(sut_path)
    evaluator = load_evaluator_config(evaluator_path)
    return {
        "sut": {"spec": asdict(sut.spec), "config_sha256": sha256_file(Path(sut_path))},
        "evaluator": {
            "profile_id": evaluator.profile_id,
            "top_ns": list(evaluator.top_ns),
            "retrieval_input": evaluator.retrieval_input,
            "context_tokenizer": evaluator.context_tokenizer,
            "answer_model": evaluator.answer_model,
            "judge_model": evaluator.judge_model,
            "config_sha256": sha256_file(Path(evaluator_path)),
        },
    }


def _nested_str_tuples(raw: Any) -> tuple[tuple[str, ...], ...] | None:
    if raw is None:
        return None
    return tuple(tuple(str(val) for val in row) for row in raw)


def evaluation_from_mapping(payload: Mapping[str, Any]) -> QueryEvaluation:
    """Deserialize a ``QueryEvaluation`` record from a query-result JSON mapping."""
    return QueryEvaluation(
        query_id=str(payload["query_id"]),
        source_id=str(payload["source_id"]),
        history_id=str(payload["history_id"]),
        canonical_family=TaskFamily(str(payload["canonical_family"])),
        raw_family=str(payload["raw_family"]),
        protocol_id=str(payload["protocol_id"]),
        context_profile_id=str(payload["context_profile_id"]),
        feature_arm=str(payload["feature_arm"]),
        top_k=int(payload["top_k"]),
        status=str(payload["status"]),
        retrieval_status=payload.get("retrieval_status"),
        qa_status=payload.get("qa_status"),
        provenance_status=str(payload.get("provenance_status", "supported")),
        usage_observed=bool(payload.get("usage_observed", False)),
        ranked_event_ids=tuple(str(item) for item in payload.get("ranked_event_ids", ())),
        relevant_event_ids=tuple(str(item) for item in payload.get("relevant_event_ids", ())),
        returned_session_ids=_nested_str_tuples(payload.get("returned_session_ids", ())) or (),
        gold_session_ids=tuple(str(item) for item in payload.get("gold_session_ids", ())),
        events_by_item=_nested_str_tuples(payload.get("events_by_item")),
        sessions_by_item=_nested_str_tuples(payload.get("sessions_by_item")),
        answer_score=payload.get("answer_score"),
        judge_score=payload.get("judge_score"),
        judge_passed=payload.get("judge_passed"),
        primary_metric_name=str(payload.get("primary_metric_name", "")),
        primary_metric_value=payload.get("primary_metric_value"),
        cache_status=str(payload.get("cache_status", "unknown")),
        prompt_tokens=int(payload.get("prompt_tokens", 0)),
        completion_tokens=int(payload.get("completion_tokens", 0)),
        upstream_requests=int(payload.get("upstream_requests", 0)),
        latency_ms=payload.get("latency_ms"),
        upstream_latency_ms=payload.get("upstream_latency_ms"),
        metrics=dict(payload.get("metrics", {})),
    )


def _read_query_cutoffs(artifact_root: Path, query_id: str) -> Mapping[str, Any]:
    target = artifact_root / query_result_path(query_id)
    if not target.is_file():
        return {}
    payload = json.loads(target.read_text(encoding="utf-8"))
    if payload.get("schema_version") == 4 and isinstance(payload.get("cutoffs"), Mapping):
        return payload["cutoffs"]
    return {}


def _fallback_evaluation(
    bundle: SelectedBenchmarkBundle,
    query: QueryCase,
    cutoff: int,
    status: str,
) -> QueryEvaluation:
    return QueryEvaluation(
        query_id=query.query_id,
        source_id=bundle.source_id,
        history_id=query.history_id,
        canonical_family=query.canonical_family,
        raw_family=query.raw_family,
        protocol_id="unresolved",
        context_profile_id=bundle.context_profile.profile_id,
        feature_arm=os.getenv("CANONICAL_FEATURE_ARM", "baseline"),
        top_k=cutoff,
        status=status,
        retrieval_status="failed",
        qa_status="unavailable",
        relevant_event_ids=query.evidence_event_ids,
        gold_session_ids=query.answer_session_ids,
    )


def collect_evaluations(
    jobs: Sequence[EvaluationJob],
    selections: Mapping[str, SelectedBenchmarkBundle],
    artifact_root: Path,
    *,
    cutoffs: tuple[int, ...] | None = None,
) -> list[QueryEvaluation]:
    """Collect per-(query, cutoff) ``QueryEvaluation`` rows with failed/blocked fallbacks."""
    active_cutoffs = cutoffs if cutoffs is not None else comparison_cutoffs()
    queries = {q.query_id: (b, q) for b in selections.values() for q in b.queries}
    evaluations: list[QueryEvaluation] = []
    for job in jobs:
        if job.kind != "query_eval":
            continue
        bundle, query = queries[job.query_id]
        rows = _read_query_cutoffs(artifact_root, query.query_id)
        parsed_cutoffs: set[int] = set()
        for cutoff in active_cutoffs:
            row = rows.get(str(cutoff))
            raw_eval = row.get("evaluation") if isinstance(row, Mapping) else None
            if not isinstance(raw_eval, Mapping):
                continue
            evaluation = evaluation_from_mapping(raw_eval)
            if evaluation.query_id != query.query_id or evaluation.top_k != cutoff:
                raise ValueError(f"query result identity mismatch for {query.query_id} top{cutoff}")
            evaluations.append(evaluation)
            parsed_cutoffs.add(cutoff)
        fallback_status = "blocked" if job.status == "blocked" else "failed"
        for cutoff in active_cutoffs:
            if cutoff not in parsed_cutoffs:
                evaluations.append(_fallback_evaluation(bundle, query, cutoff, fallback_status))
    return sorted(evaluations, key=lambda item: (item.query_id, item.top_k))


def collect_add_metrics(
    jobs: Sequence[EvaluationJob],
    selections: Mapping[str, SelectedBenchmarkBundle],
    experiment_root: Path,
) -> dict[str, Any]:
    """Aggregate per-source history ingestion wall-time and add-stage token usage."""
    source_by_history = {
        h.history_id: b.source_id for b in selections.values() for h in b.histories
    }
    by_source: dict[str, list[Mapping[str, Any]]] = {}
    for job in jobs:
        if job.kind != "history_build":
            continue
        path = experiment_root / "canonical-worker" / job.kind / job.job_id / "add_metrics.json"
        if not path.is_file():
            by_source.setdefault(source_by_history[job.history_id], []).append(
                {
                    "history_id": job.history_id,
                    "status": job.status,
                    "wall_ms": None,
                    "turns": [],
                    "usage": {},
                }
            )
            continue
        row = {**json.loads(path.read_text(encoding="utf-8")), "job_status": job.status}
        by_source.setdefault(str(row["source_id"]), []).append(row)

    result: dict[str, Any] = {}
    for source_id, histories in by_source.items():
        turns = [turn for history in histories for turn in history["turns"]]
        turn_times = [float(t["wall_ms"]) for t in turns if t.get("wall_ms") is not None]
        hist_times = [float(r["wall_ms"]) for r in histories if r.get("wall_ms") is not None]
        deferred = [
            float(r["deferred_build_wall_ms"])
            for r in histories
            if r.get("deferred_build_wall_ms") is not None
        ]
        counts = Counter(r.get("job_status", r.get("status", "unknown")) for r in histories)
        result[source_id] = {
            "history_count": len(histories),
            "turn_count": len(turns),
            "status_counts": dict(sorted(counts.items())),
            "turn_total_wall_ms": sum(turn_times),
            "turn_wall_ms": distribution(turn_times),
            "history_wall_ms": distribution(hist_times),
            "usage": sum_add_usage(histories),
            "deferred_build_wall_ms": distribution(deferred),
        }
    return result


def collect_reuse_metrics(
    jobs: Sequence[EvaluationJob],
    experiment_root: Path,
    *,
    require_reused: bool = False,
) -> dict[str, Any]:
    """Aggregate inherited wall-time and usage metrics for reused history builds."""
    rows: list[Mapping[str, Any]] = []
    missing: list[str] = []
    for job in jobs:
        if job.kind != "history_build" or job.status != "succeeded":
            continue
        path = experiment_root / "canonical-worker" / job.kind / job.job_id / "add_metrics.json"
        if not path.is_file():
            missing.append(job.history_id)
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("status") == "reused":
            rows.append(payload)
        elif require_reused:
            raise CanonicalLauncherError(
                f"reused history {job.history_id} did not record reuse metrics"
            )
    if not rows and not missing:
        return {}

    by_source: dict[str, list[Mapping[str, Any]]] = {}
    inherited_walls: dict[str, list[float]] = {}
    inherited_turns: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        source_id = str(row["source_id"])
        inherited = row.get("inherited_source")
        if not isinstance(inherited, Mapping):
            raise CanonicalLauncherError(
                f"reused history {row.get('history_id')} lacks inherited add metrics"
            )
        by_source.setdefault(source_id, []).append(row)
        inherited_walls.setdefault(source_id, []).append(float(inherited["wall_ms"]))
        inherited_turns.setdefault(source_id, []).extend(inherited.get("turns", ()))

    return {
        "reused_history_count": len(rows),
        "missing_reuse_metrics": sorted(missing),
        "by_source": {
            src: {
                "history_count": len(src_rows),
                "inherited_history_wall_ms": distribution(inherited_walls[src]),
                "inherited_usage": sum_add_usage(inherited_turns[src]),
            }
            for src, src_rows in sorted(by_source.items())
        },
    }


def _collect_stage_rows_from_cutoffs(
    cutoffs: Mapping[str, Any],
    by_stage: dict[str, list[Mapping[str, Any]]],
) -> bool:
    observed = False
    for row in cutoffs.values():
        cost = row.get("cost") if isinstance(row, Mapping) else None
        stages = cost.get("by_stage") if isinstance(cost, Mapping) else None
        if not isinstance(stages, Mapping):
            continue
        for stage, values in stages.items():
            if isinstance(values, Mapping):
                by_stage.setdefault(str(stage), []).append(values)
                observed = True
    return observed


def _has_upstream_latency(val: Mapping[str, Any]) -> bool:
    return int(val.get("upstream_latency_count", 0)) > 0 and _is_real_number(
        val.get("upstream_latency_ms_sum")
    )


def _sum_stage_int(values: Sequence[Mapping[str, Any]], name: str) -> int:
    return sum(int(item.get(name, 0)) for item in values if _is_strict_int(item.get(name, 0)))


def collect_query_cost_metrics(
    jobs: Sequence[EvaluationJob],
    artifact_root: Path,
) -> dict[str, Any]:
    """Aggregate per-stage token and latency cost distributions across query_eval jobs."""
    by_stage: dict[str, list[Mapping[str, Any]]] = {}
    observed = 0
    missing: list[str] = []
    for job in jobs:
        if job.kind != "query_eval":
            continue
        target = artifact_root / query_result_path(job.query_id)
        if not target.is_file():
            missing.append(job.query_id)
            continue
        cutoffs = json.loads(target.read_text(encoding="utf-8")).get("cutoffs", {})
        if isinstance(cutoffs, Mapping) and _collect_stage_rows_from_cutoffs(cutoffs, by_stage):
            observed += 1
        else:
            missing.append(job.query_id)

    stage_summary: dict[str, Any] = {}
    for stage, values in sorted(by_stage.items()):
        latencies = [
            float(val["latency_ms_sum"])
            for val in values
            if _is_real_number(val.get("latency_ms_sum"))
        ]
        up_latencies = [
            float(val["upstream_latency_ms_sum"]) for val in values if _has_upstream_latency(val)
        ]
        stage_summary[stage] = {
            **{field: _sum_stage_int(values, field) for field in _STAGE_INT_FIELDS},
            "latency_ms": distribution(latencies),
            "upstream_latency_ms": distribution(up_latencies),
        }
    return {
        "observed_query_count": observed,
        "missing_query_count": len(missing),
        "missing_query_ids": sorted(missing),
        "by_stage": stage_summary,
    }


def _is_run_complete(
    snapshot: EvaluationJobSnapshot,
    evaluations: Sequence[QueryEvaluation],
    expected_count: int,
) -> bool:
    no_failures = snapshot.failed == 0 and snapshot.blocked == 0 and snapshot.cancelled == 0
    if not snapshot.terminal or not no_failures or len(evaluations) != expected_count:
        return False
    return all(item.status == "succeeded" for item in evaluations)


def freeze_canonical_run(
    request: FreezeRunRequest,
    *,
    on_report_written: Callable[[], None] | None = None,
    on_status_decided: Callable[[str], None] | None = None,
) -> CanonicalRunResult:
    """Build and write canonical reports, launcher summary JSON, and completion markers."""
    active_cutoffs = request.cutoffs if request.cutoffs is not None else comparison_cutoffs()
    evaluations = collect_evaluations(
        request.jobs, request.selections, request.artifact_root, cutoffs=active_cutoffs
    )
    report = build_evaluation_report(
        evaluations,
        selections=tuple(request.selections.values()),
        campaign={
            "run_id": request.identity.run_id,
            "attempt_id": request.identity.attempt_id,
            "method_fingerprint": request.identity.method_fingerprint,
            "deployment_id": request.identity.deployment_id,
            "frozen_manifest_sha256": request.frozen_manifest_sha256,
            "selection_digest": selection_digest(request.selections),
            "query_manifest_sha256": query_manifest_sha256(request.selections),
        },
        extra={
            "jobs": snapshot_value(request.snapshot),
            "worker_result": snapshot_value(request.jobs_result),
            "add": collect_add_metrics(request.jobs, request.selections, request.experiment_root),
            "reuse": collect_reuse_metrics(
                request.jobs,
                request.experiment_root,
                require_reused=bool(request.reuse_result_root),
            ),
            "query_costs": collect_query_cost_metrics(request.jobs, request.artifact_root),
            "comparison": comparison_identity(),
        },
    )
    written = write_evaluation_report(report, request.experiment_root)
    if on_report_written is not None:
        on_report_written()

    total_queries = sum(len(bundle.queries) for bundle in request.selections.values())
    complete = _is_run_complete(request.snapshot, evaluations, total_queries * len(active_cutoffs))
    terminal_status = "completed" if complete else "failed"
    if on_status_decided is not None:
        on_status_decided(terminal_status)

    finished_at = now_iso(utc=True)
    atomic_write_json(
        request.experiment_root / "runtime/canonical-launcher.json",
        snapshot_value(
            {
                "schema_version": 1,
                "run_id": request.identity.run_id,
                "status": terminal_status,
                "jobs": request.snapshot,
                "worker_result": request.jobs_result,
                "report_json": written["json_path"],
                "report_markdown": written["markdown_path"],
                "finished_at": finished_at,
            }
        ),
        sort_keys=True,
    )
    marker = "EXPERIMENT_COMPLETE" if complete else "EXPERIMENT_FAILED"
    atomic_write_text(request.experiment_root / marker, f"{finished_at}\n")
    return CanonicalRunResult(
        jobs=request.jobs_result,
        snapshot=request.snapshot,
        report_json=str(written["json_path"]),
        report_markdown=str(written["markdown_path"]),
        complete=complete,
    )


__all__ = [
    "CANONICAL_CUTOFFS",
    "CanonicalRunResult",
    "FreezeRunRequest",
    "collect_add_metrics",
    "collect_evaluations",
    "collect_query_cost_metrics",
    "collect_reuse_metrics",
    "comparison_cutoffs",
    "comparison_identity",
    "evaluation_from_mapping",
    "freeze_canonical_run",
]
