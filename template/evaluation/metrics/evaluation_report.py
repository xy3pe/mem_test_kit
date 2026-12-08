"""Deterministic multi-dataset evaluation metrics and report artifacts."""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts.benchmark import SelectedBenchmarkBundle, TaskFamily
from ..contracts.specs import ContractError, canonical_sha256


REPORT_SCHEMA_VERSION = 3
_REPORT_STATUSES = frozenset(
    {"succeeded", "failed", "blocked", "excluded", "quarantined"}
)
_COMPONENT_STATUSES = frozenset(
    {"succeeded", "failed", "blocked", "unavailable", "skipped"}
)
_CACHE_STATUSES = frozenset({"hit", "miss", "bypass", "unknown"})
CANONICAL_CUTOFFS = (10, 20, 50, 100, 200)
_CUTOFFS = (1, 5, *CANONICAL_CUTOFFS)


def _require_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be a non-empty string")


def _optional_score(value: float | None, name: str) -> None:
    if value is None:
        return
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) <= 1.0
    ):
        raise ContractError(f"{name} must be between zero and one or None")


def _unique_text(values: tuple[str, ...], name: str) -> None:
    if any(not isinstance(value, str) or not value for value in values):
        raise ContractError(f"{name} must contain non-empty strings")
    if len(values) != len(set(values)):
        raise ContractError(f"{name} must not contain duplicates")


@dataclass(frozen=True)
class QueryEvaluation:
    query_id: str
    source_id: str
    history_id: str
    canonical_family: TaskFamily
    raw_family: str
    protocol_id: str
    context_profile_id: str
    feature_arm: str
    top_k: int
    status: str = "succeeded"
    retrieval_status: str | None = None
    qa_status: str | None = None
    provenance_status: str = "supported"
    usage_observed: bool = False
    ranked_event_ids: tuple[str, ...] = ()
    relevant_event_ids: tuple[str, ...] = ()
    returned_session_ids: tuple[tuple[str, ...], ...] = ()
    events_by_item: tuple[tuple[str, ...], ...] | None = None
    sessions_by_item: tuple[tuple[str, ...], ...] | None = None
    gold_session_ids: tuple[str, ...] = ()
    answer_score: float | None = None
    judge_score: float | None = None
    judge_passed: bool | None = None
    primary_metric_name: str = ""
    primary_metric_value: float | None = None
    cache_status: str = "unknown"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    upstream_requests: int = 0
    latency_ms: float | None = None
    upstream_latency_ms: float | None = None
    metrics: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for value, name in (
            (self.query_id, "evaluation query_id"),
            (self.source_id, "evaluation source_id"),
            (self.history_id, "evaluation history_id"),
            (self.raw_family, "evaluation raw_family"),
            (self.protocol_id, "evaluation protocol_id"),
            (self.context_profile_id, "evaluation context_profile_id"),
            (self.feature_arm, "evaluation feature_arm"),
        ):
            _require_text(value, name)
        if not isinstance(self.canonical_family, TaskFamily):
            raise ContractError("evaluation canonical_family must be TaskFamily")
        if (
            not isinstance(self.top_k, int)
            or isinstance(self.top_k, bool)
            or self.top_k <= 0
        ):
            raise ContractError("evaluation top_k must be positive")
        if self.status not in _REPORT_STATUSES:
            raise ContractError(f"unknown evaluation status: {self.status}")
        for value, name in (
            (self.retrieval_status, "retrieval_status"),
            (self.qa_status, "qa_status"),
        ):
            if value is not None and value not in _COMPONENT_STATUSES:
                raise ContractError(f"unknown {name}: {value}")
        if self.provenance_status not in {
            "supported",
            "unavailable",
            "partial",
        }:
            raise ContractError(
                f"unknown provenance_status: {self.provenance_status}"
            )
        if type(self.usage_observed) is not bool:
            raise ContractError("usage_observed must be boolean")
        _unique_text(self.ranked_event_ids, "ranked_event_ids")
        _unique_text(self.relevant_event_ids, "relevant_event_ids")
        _unique_text(self.gold_session_ids, "gold_session_ids")
        if any(
            not isinstance(sessions, tuple)
            or not sessions
            or any(not isinstance(item, str) or not item for item in sessions)
            for sessions in self.returned_session_ids
        ):
            raise ContractError(
                "returned_session_ids must contain non-empty session tuples"
            )
        if self.returned_session_ids and len(self.returned_session_ids) != len(
            self.ranked_event_ids
        ):
            raise ContractError(
                "returned_session_ids must align with ranked_event_ids"
            )
        _optional_score(self.answer_score, "answer_score")
        _optional_score(self.judge_score, "judge_score")
        if self.judge_passed is not None and not isinstance(self.judge_passed, bool):
            raise ContractError("judge_passed must be boolean or None")
        if not isinstance(self.primary_metric_name, str):
            raise ContractError("primary_metric_name must be a string")
        _optional_score(self.primary_metric_value, "primary_metric_value")
        if bool(self.primary_metric_name) != (
            self.primary_metric_value is not None
        ):
            raise ContractError(
                "primary metric name and value must be set together"
            )
        if self.cache_status not in _CACHE_STATUSES:
            raise ContractError(f"unknown cache_status: {self.cache_status}")
        for value, name in (
            (self.prompt_tokens, "prompt_tokens"),
            (self.completion_tokens, "completion_tokens"),
            (self.upstream_requests, "upstream_requests"),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ContractError(f"{name} must be a non-negative integer")
        if self.cache_status == "hit" and self.upstream_requests != 0:
            raise ContractError("cache hit evaluation cannot report upstream_requests")
        if self.latency_ms is not None and (
            not isinstance(self.latency_ms, (int, float))
            or isinstance(self.latency_ms, bool)
            or not math.isfinite(float(self.latency_ms))
            or self.latency_ms < 0
        ):
            raise ContractError("latency_ms must be non-negative or None")
        if self.upstream_latency_ms is not None and (
            not isinstance(self.upstream_latency_ms, (int, float))
            or isinstance(self.upstream_latency_ms, bool)
            or not math.isfinite(float(self.upstream_latency_ms))
            or self.upstream_latency_ms < 0
        ):
            raise ContractError("upstream_latency_ms must be non-negative or None")
        if self.cache_status == "hit" and self.upstream_latency_ms is not None:
            raise ContractError(
                "cache hit evaluation cannot report upstream_latency_ms"
            )
        if not isinstance(self.metrics, Mapping) or any(
            not isinstance(key, str)
            or not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(float(value))
            for key, value in self.metrics.items()
        ):
            raise ContractError("metrics must map names to finite numbers")

    @property
    def retrieval_succeeded(self) -> bool:
        return (self.retrieval_status or self.status) == "succeeded"

    @property
    def qa_succeeded(self) -> bool:
        return (self.qa_status or self.status) == "succeeded"


def _mean(values: Sequence[float]) -> float | None:
    return statistics.fmean(values) if values else None


def _distribution(values: Sequence[float]) -> Mapping[str, float | int | None]:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return {
            "count": 0,
            "avg": None,
            "p50": None,
            "p95": None,
            "p99": None,
            "min": None,
            "max": None,
        }
    return {
        "count": len(ordered),
        "avg": statistics.fmean(ordered),
        "p50": statistics.median(ordered),
        "p95": (
            statistics.quantiles(ordered, n=100, method="inclusive")[94]
            if len(ordered) >= 2
            else ordered[0]
        ),
        "p99": (
            statistics.quantiles(ordered, n=100, method="inclusive")[98]
            if len(ordered) >= 2
            else ordered[0]
        ),
        "min": ordered[0],
        "max": ordered[-1],
    }


def _event_metrics(
    evaluations: Sequence[QueryEvaluation],
    *,
    cutoff: int,
) -> dict[str, Any]:
    graded = [item for item in evaluations if item.relevant_event_ids]
    event_ranks = [
        (item, _first_ranks(
            tuple((event,) for event in item.ranked_event_ids)
            if item.events_by_item is None else item.events_by_item
        ))
        for item in graded
    ]
    result: dict[str, Any] = {"graded_events": len(graded)}
    recalls: list[float] = []
    precisions: list[float] = []
    hits: list[float] = []
    ndcgs: list[float] = []
    for item, ranks in event_ranks:
        relevant = set(item.relevant_event_ids)
        matched = [rank for event, rank in ranks.items()
                   if event in relevant and rank <= cutoff]
        hit_count = len(matched)
        recalls.append(hit_count / len(relevant))
        precisions.append(hit_count / cutoff)
        hits.append(1.0 if hit_count else 0.0)
        if item.events_by_item is not None:
            continue
        dcg = sum(1.0 / math.log2(rank + 1) for rank in matched)
        ideal = sum(
            1.0 / math.log2(index + 2)
            for index in range(min(len(relevant), cutoff))
        )
        ndcgs.append(dcg / ideal if ideal else 0.0)
    result[f"recall@{cutoff}"] = _mean(recalls)
    result[f"precision@{cutoff}"] = _mean(precisions)
    result[f"hit@{cutoff}"] = _mean(hits)
    result[f"ndcg@{cutoff}"] = _mean(ndcgs) if ndcgs else None
    reciprocal_ranks = []
    for item, ranks in event_ranks:
        relevant = set(item.relevant_event_ids)
        reciprocal_ranks.append(
            next(
                (
                    1.0 / rank
                    for event_id, rank in ranks.items()
                    if event_id in relevant
                ),
                0.0,
            )
        )
    result["mrr"] = _mean(reciprocal_ranks)
    return result


def _first_ranks(rows: Sequence[Sequence[str]]) -> dict[str, int]:
    ranks: dict[str, int] = {}
    for rank, values in enumerate(rows, 1):
        for value in values:
            ranks.setdefault(value, rank)
    return ranks


def _ordered_sessions(item: QueryEvaluation) -> tuple[str, ...]:
    ordered: list[str] = []
    seen: set[str] = set()
    for sessions in item.returned_session_ids:
        for session_id in sessions:
            if session_id not in seen:
                seen.add(session_id)
                ordered.append(session_id)
    return tuple(ordered)


def _session_metrics(
    evaluations: Sequence[QueryEvaluation],
    *,
    cutoff: int,
) -> dict[str, Any]:
    graded = [item for item in evaluations if item.gold_session_ids]
    result: dict[str, Any] = {"graded_sessions": len(graded)}
    first_ranks: list[float] = []
    recalls: list[float] = []
    enrichments: list[float] = []
    for item in graded:
        gold = set(item.gold_session_ids)
        aligned = (
            item.returned_session_ids if item.sessions_by_item is None
            else item.sessions_by_item
        )[:cutoff]
        sessions = (
            _ordered_sessions(item)[:cutoff] if item.sessions_by_item is None
            else {session for row in aligned for session in row}
        )
        recalls.append(
            len(gold.intersection(sessions)) / len(gold) if gold else 0.0
        )
        enrichments.append(
            sum(1 for sessions in aligned if gold.intersection(sessions))
            / len(aligned)
            if aligned
            else 0.0
        )
    result[f"session_recall@{cutoff}"] = _mean(recalls)
    result[f"session_enrichment@{cutoff}"] = _mean(enrichments)
    for item in graded:
        gold = set(item.gold_session_ids)
        first_ranks.append(
            next(
                (
                    float(index + 1)
                    for index, sessions in enumerate(
                        tuple((session,) for session in _ordered_sessions(item))
                        if item.sessions_by_item is None else item.sessions_by_item
                    )
                    if gold.intersection(sessions)
                ),
                0.0,
            )
        )
    result["first_relevant_session_rank"] = _distribution(
        [rank for rank in first_ranks if rank > 0]
    )
    result["missing_relevant_session_count"] = sum(
        1 for rank in first_ranks if rank == 0
    )
    return result


def _rank_distribution(evaluations: Sequence[QueryEvaluation]) -> Mapping[str, int]:
    buckets = {
        "1": 0,
        "2-3": 0,
        "4-5": 0,
        "6-10": 0,
        "11-20": 0,
        "21-50": 0,
        ">50": 0,
        "missing": 0,
    }
    for item in evaluations:
        relevant = set(item.relevant_event_ids)
        if not relevant:
            continue
        ranks = _first_ranks(
            tuple((event,) for event in item.ranked_event_ids)
            if item.events_by_item is None else item.events_by_item
        )
        rank = next(
            (
                rank
                for event_id, rank in ranks.items()
                if event_id in relevant
            ),
            None,
        )
        if rank is None:
            buckets["missing"] += 1
        elif rank == 1:
            buckets["1"] += 1
        elif rank <= 3:
            buckets["2-3"] += 1
        elif rank <= 5:
            buckets["4-5"] += 1
        elif rank <= 10:
            buckets["6-10"] += 1
        elif rank <= 20:
            buckets["11-20"] += 1
        elif rank <= 50:
            buckets["21-50"] += 1
        else:
            buckets[">50"] += 1
    return buckets


def _group_metrics(evaluations: Sequence[QueryEvaluation]) -> dict[str, Any]:
    cutoffs = {item.top_k for item in evaluations}
    if len(cutoffs) != 1:
        raise ContractError("report group values must share one top_k")
    cutoff = next(iter(cutoffs))
    retrieval = [item for item in evaluations if item.retrieval_succeeded]
    graded_retrieval = [
        item
        for item in retrieval
        if item.provenance_status == "supported"
    ]
    formal = [item for item in evaluations if item.qa_succeeded]
    cost_items = [item for item in evaluations if item.usage_observed]
    if formal and any(
        item.primary_metric_value is None for item in formal
    ):
        raise ContractError(
            "successful evaluations must provide primary_metric_value"
        )
    primary_values_by_name: dict[str, list[float]] = defaultdict(list)
    for item in formal:
        if item.primary_metric_name:
            primary_values_by_name[item.primary_metric_name].append(
                float(item.primary_metric_value)
            )
    primary_scores = [
        {
            "name": name,
            "value": _mean(values),
            "count": len(values),
            "aggregation": "mean",
        }
        for name, values in sorted(primary_values_by_name.items())
    ]
    if not primary_scores:
        primary_score = {
            "name": "",
            "value": None,
            "count": 0,
            "aggregation": "mean",
        }
    elif len(primary_scores) == 1:
        primary_score = primary_scores[0]
    else:
        primary_score = {
            "name": "multiple",
            "value": None,
            "count": len(formal),
            "aggregation": "not_applicable",
        }
    status_counts = Counter(item.status for item in evaluations)
    cache_counts = Counter(item.cache_status for item in formal)
    answer_scores = [
        float(item.answer_score)
        for item in formal
        if item.answer_score is not None
    ]
    judge_scores = [
        float(item.judge_score)
        for item in formal
        if item.judge_score is not None
    ]
    judge_passed = [
        1.0 if item.judge_passed else 0.0
        for item in formal
        if item.judge_passed is not None
    ]
    extra: dict[str, list[float]] = defaultdict(list)
    for item in formal:
        for name, value in item.metrics.items():
            extra[name].append(float(value))
    cache_requests = sum(cache_counts.values())
    cache_hit_rate = (
        cache_counts.get("hit", 0) / cache_requests if cache_requests else None
    )
    wall_latency_dist = _distribution(
        [
            float(item.latency_ms)
            for item in formal
            if item.latency_ms is not None
        ]
    )
    upstream_latencies = [
        float(
            item.upstream_latency_ms
            if item.upstream_latency_ms is not None
            else item.latency_ms
        )
        for item in formal
        if item.cache_status != "hit"
        and (
            item.upstream_latency_ms is not None
            or item.latency_ms is not None
        )
    ]
    upstream_latency_dist = _distribution(upstream_latencies)
    return {
        "status_counts": dict(sorted(status_counts.items())),
        "retrieval_query_count": len(retrieval),
        "qa_query_count": len(formal),
        "formal_query_count": len(formal),
        "graded_retrieval_count": len(graded_retrieval),
        "unavailable_provenance_count": sum(
            item.provenance_status != "supported" for item in retrieval
        ),
        "event_metrics": _event_metrics(graded_retrieval, cutoff=cutoff),
        "session_metrics": _session_metrics(graded_retrieval, cutoff=cutoff),
        "event_rank_distribution": _rank_distribution(graded_retrieval),
        "answer": {
            "count": len(answer_scores),
            "mean_score": _mean(answer_scores),
        },
        "judge": {
            "count": len(judge_scores),
            "mean_score": _mean(judge_scores),
            "pass_count": int(sum(judge_passed)),
            "pass_rate": _mean(judge_passed),
        },
        "primary_score": primary_score,
        "primary_scores": primary_scores,
        "cache": {
            "counts": dict(sorted(cache_counts.items())),
            "hit_rate": cache_hit_rate,
            "upstream_requests": sum(
                item.upstream_requests for item in cost_items
            ),
        },
        "cache_hit_rate": cache_hit_rate,
        "usage": {
            "observed_query_count": len(cost_items),
            "missing_query_count": len(evaluations) - len(cost_items),
            "prompt_tokens": sum(item.prompt_tokens for item in cost_items),
            "completion_tokens": sum(item.completion_tokens for item in cost_items),
            "total_tokens": sum(
                item.prompt_tokens + item.completion_tokens for item in cost_items
            ),
        },
        "latency_ms": wall_latency_dist,
        "wall_latency_ms": dict(wall_latency_dist),
        "upstream_latency_ms": upstream_latency_dist,
        "upstream_sample_count": len(upstream_latencies),
        "extra_metrics": {
            name: {"count": len(values), "mean": _mean(values)}
            for name, values in sorted(extra.items())
        },
    }


def _selection_payload(bundle: SelectedBenchmarkBundle) -> Mapping[str, Any]:
    diagnostics = bundle.diagnostics
    return {
        "source_id": bundle.source_id,
        "source_version": bundle.source_version,
        "mapping_version": bundle.mapping_version,
        "context_profile": {
            "profile_id": bundle.context_profile.profile_id,
            "source_variant": bundle.context_profile.source_variant,
            "token_budget": bundle.context_profile.token_budget,
        },
        "sampling_algorithm_version": bundle.sampling_algorithm_version,
        "diagnostics": {
            "requested_query_count_by_family": dict(
                diagnostics.requested_query_count_by_family
            ),
            "eligible_query_count_by_family": dict(
                diagnostics.eligible_query_count_by_family
            ),
            "actual_query_count_by_family": dict(
                diagnostics.actual_query_count_by_family
            ),
            "candidate_history_count_by_family": dict(
                diagnostics.candidate_history_count_by_family
            ),
            "selected_history_count_by_family": dict(
                diagnostics.selected_history_count_by_family
            ),
            "selected_history_count": diagnostics.selected_history_count,
            "history_reuse_count": diagnostics.history_reuse_count,
            "random_tie_break_digest": diagnostics.random_tie_break_digest,
            "capacity_failures": list(diagnostics.capacity_failures),
        },
    }


def build_evaluation_report(
    evaluations: Sequence[QueryEvaluation],
    *,
    selections: Sequence[SelectedBenchmarkBundle] = (),
    campaign: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if any(not isinstance(item, QueryEvaluation) for item in evaluations):
        raise ContractError("evaluations must contain QueryEvaluation values")
    query_ids = [(item.query_id, item.top_k) for item in evaluations]
    if len(query_ids) != len(set(query_ids)):
        raise ContractError("evaluation query ids must be unique within each cutoff")
    selection_payloads: dict[str, Any] = {}
    for bundle in selections:
        if not isinstance(bundle, SelectedBenchmarkBundle):
            raise ContractError("selections must contain SelectedBenchmarkBundle")
        if bundle.source_id in selection_payloads:
            raise ContractError(f"duplicate selection source: {bundle.source_id}")
        selection_payloads[bundle.source_id] = _selection_payload(bundle)
    if campaign is not None and not isinstance(campaign, Mapping):
        raise ContractError("campaign metadata must be a mapping or None")
    if extra is not None and not isinstance(extra, Mapping):
        raise ContractError("extra report metadata must be a mapping or None")

    grouped: dict[
        tuple[str, str, str, str, int, str], list[QueryEvaluation]
    ] = defaultdict(list)
    for item in evaluations:
        grouped[
            (
                item.source_id,
                item.canonical_family.value,
                item.protocol_id,
                item.raw_family,
                item.top_k,
                item.feature_arm,
            )
        ].append(item)

    groups = []
    for key in sorted(grouped):
        items = grouped[key]
        groups.append(
            {
                "source_id": key[0],
                "canonical_family": key[1],
                "protocol_id": key[2],
                "raw_family": key[3],
                "top_k": key[4],
                "feature_arm": key[5],
                "metrics": _group_metrics(items),
            }
        )
    status_counts = Counter(item.status for item in evaluations)
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "report_kind": "canonical_memory_evaluation",
        "status_counts": dict(sorted(status_counts.items())),
        "query_count": len({item.query_id for item in evaluations}),
        "query_cutoff_count": len(evaluations),
        "source_ids": sorted({item.source_id for item in evaluations}),
        "selections": selection_payloads,
        "campaign": dict(campaign or {}),
        "extra": dict(extra or {}),
        "groups": groups,
        "source_cutoffs": [
            {
                "source_id": source_id,
                "top_k": top_k,
                "metrics": _group_metrics([
                    item for item in evaluations
                    if item.source_id == source_id and item.top_k == top_k
                ]),
            }
            for source_id, top_k in sorted({
                (item.source_id, item.top_k) for item in evaluations
            })
        ],
    }
    report["report_content_sha256"] = canonical_sha256(report)
    return report


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(raw)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _markdown_cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value).replace("|", "\\|")


def render_evaluation_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# Canonical Memory Evaluation Report",
        "",
        f"- Queries: {report.get('query_count', 0)}",
        f"- Sources: {', '.join(report.get('source_ids', [])) or '-'}",
        "",
        "| Source | Family | Protocol | Raw family | Top K | Arm | Retrieval N | QA N | Primary metric | Score | Recall@N | Precision@N | Hit@N | Cache hit |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for group in report.get("groups", []):
        metrics = group["metrics"]
        event_metrics = metrics["event_metrics"]
        primary = metrics["primary_score"]
        cache = metrics["cache"]
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(value)
                for value in (
                    group["source_id"],
                    group["canonical_family"],
                    group["protocol_id"],
                    group["raw_family"],
                    group["top_k"],
                    group["feature_arm"],
                    metrics["retrieval_query_count"],
                    metrics["qa_query_count"],
                    primary["name"],
                    primary["value"],
                    event_metrics[f"recall@{group['top_k']}"],
                    event_metrics[f"precision@{group['top_k']}"],
                    event_metrics[f"hit@{group['top_k']}"],
                    cache["hit_rate"],
                )
            )
            + " |"
        )
    lines.extend((
        "", "| Source | Top K | Graded QA | Accuracy | Graded recall | Event recall | Session recall |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ))
    for row in report.get("source_cutoffs", []):
        metrics = row["metrics"]
        cutoff = row["top_k"]
        lines.append("| " + " | ".join(map(_markdown_cell, (
            row["source_id"], cutoff, metrics["judge"]["count"],
            metrics["judge"]["pass_rate"], metrics["event_metrics"]["graded_events"],
            metrics["event_metrics"].get(f"recall@{cutoff}"),
            metrics["session_metrics"].get(f"session_recall@{cutoff}"),
        ))) + " |")
    return "\n".join(lines) + "\n"


def write_evaluation_report(
    report: Mapping[str, Any],
    output_dir: str | Path,
) -> Mapping[str, Any]:
    if not isinstance(report, Mapping):
        raise ContractError("report must be a mapping")
    root = Path(output_dir)
    json_bytes = (
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    markdown_bytes = render_evaluation_markdown(report).encode("utf-8")
    json_path = root / "report.json"
    markdown_path = root / "report.md"
    _atomic_write_bytes(json_path, json_bytes)
    _atomic_write_bytes(markdown_path, markdown_bytes)
    return {
        "json_path": str(json_path.resolve()),
        "json_sha256": hashlib.sha256(json_bytes).hexdigest(),
        "markdown_path": str(markdown_path.resolve()),
        "markdown_sha256": hashlib.sha256(markdown_bytes).hexdigest(),
    }


def summarize_primary_scores(
    evaluations: Sequence[QueryEvaluation],
) -> tuple[Mapping[str, Any], ...]:
    grouped: dict[tuple[str, str, str], list[QueryEvaluation]] = defaultdict(list)
    for item in evaluations:
        if item.status != "succeeded":
            continue
        grouped[(item.source_id, item.protocol_id, item.raw_family)].append(item)
    result = []
    for key in sorted(grouped):
        items = grouped[key]
        names = {
            item.primary_metric_name
            for item in items
            if item.primary_metric_name
        }
        if len(names) != 1 or any(
            item.primary_metric_value is None for item in items
        ):
            raise ContractError(
                "successful evaluations must share one explicit primary metric"
            )
        result.append(
            {
                "source_id": key[0],
                "protocol_id": key[1],
                "raw_family": key[2],
                "name": next(iter(names)),
                "value": _mean(
                    [float(item.primary_metric_value) for item in items]
                ),
                "count": len(items),
                "aggregation": "mean",
            }
        )
    return tuple(result)


__all__ = [
    "QueryEvaluation",
    "REPORT_SCHEMA_VERSION",
    "build_evaluation_report",
    "render_evaluation_markdown",
    "summarize_primary_scores",
    "write_evaluation_report",
]
