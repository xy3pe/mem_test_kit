"""Deterministic event, session, rank, and group scoring for canonical evaluation reports."""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from mem_eval.common.contracts.serialization import ContractError
from mem_eval.metrics.report_models import QueryEvaluation


def _mean(values: Sequence[float]) -> float | None:
    return statistics.fmean(values) if values else None


def _distribution(values: Sequence[float]) -> dict[str, float | int | None]:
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


def event_metrics(
    evaluations: Sequence[QueryEvaluation],
    *,
    cutoff: int,
) -> dict[str, Any]:
    """Compute Recall@k, Precision@k, Hit@k, nDCG@k, and MRR over graded evaluations."""
    graded = [item for item in evaluations if item.relevant_event_ids]
    event_ranks = [
        (
            item,
            _first_ranks(
                tuple((event,) for event in item.ranked_event_ids)
                if item.events_by_item is None
                else item.events_by_item
            ),
        )
        for item in graded
    ]
    recalls: list[float] = []
    precisions: list[float] = []
    hits: list[float] = []
    ndcgs: list[float] = []
    reciprocal_ranks: list[float] = []
    for item, ranks in event_ranks:
        relevant = set(item.relevant_event_ids)
        matched = [rank for event, rank in ranks.items() if event in relevant and rank <= cutoff]
        hit_count = len(matched)
        recalls.append(hit_count / len(relevant))
        precisions.append(hit_count / cutoff)
        hits.append(1.0 if hit_count else 0.0)
        if item.events_by_item is None:
            dcg = sum(1.0 / math.log2(rank + 1) for rank in matched)
            ideal = sum(1.0 / math.log2(index + 2) for index in range(min(len(relevant), cutoff)))
            ndcgs.append(dcg / ideal if ideal else 0.0)
        reciprocal_ranks.append(
            next((1.0 / rank for eid, rank in ranks.items() if eid in relevant), 0.0)
        )
    return {
        "graded_events": len(graded),
        f"recall@{cutoff}": _mean(recalls),
        f"precision@{cutoff}": _mean(precisions),
        f"hit@{cutoff}": _mean(hits),
        f"ndcg@{cutoff}": _mean(ndcgs) if ndcgs else None,
        "mrr": _mean(reciprocal_ranks),
    }


def session_metrics(
    evaluations: Sequence[QueryEvaluation],
    *,
    cutoff: int,
) -> dict[str, Any]:
    """Compute session recall, session enrichment, and first-relevant-session rank distribution."""
    graded = [item for item in evaluations if item.gold_session_ids]
    first_ranks: list[float] = []
    recalls: list[float] = []
    enrichments: list[float] = []
    for item in graded:
        gold = set(item.gold_session_ids)
        aligned = (
            item.returned_session_ids if item.sessions_by_item is None else item.sessions_by_item
        )[:cutoff]
        sessions: set[str] | tuple[str, ...] = (
            _ordered_sessions(item)[:cutoff]
            if item.sessions_by_item is None
            else {session for row in aligned for session in row}
        )
        recalls.append(len(gold.intersection(sessions)) / len(gold) if gold else 0.0)
        enrichments.append(
            sum(1 for row in aligned if gold.intersection(row)) / len(aligned) if aligned else 0.0
        )
        session_rows = (
            tuple((session,) for session in _ordered_sessions(item))
            if item.sessions_by_item is None
            else item.sessions_by_item
        )
        first_ranks.append(
            next(
                (float(idx + 1) for idx, row in enumerate(session_rows) if gold.intersection(row)),
                0.0,
            )
        )
    return {
        "graded_sessions": len(graded),
        f"session_recall@{cutoff}": _mean(recalls),
        f"session_enrichment@{cutoff}": _mean(enrichments),
        "first_relevant_session_rank": _distribution([r for r in first_ranks if r > 0]),
        "missing_relevant_session_count": sum(1 for r in first_ranks if r == 0),
    }


def _rank_bucket(rank: int | None) -> str:
    if rank is None:
        return "missing"
    for ceiling, label in (
        (1, "1"),
        (3, "2-3"),
        (5, "4-5"),
        (10, "6-10"),
        (20, "11-20"),
        (50, "21-50"),
    ):
        if rank <= ceiling:
            return label
    return ">50"


def rank_distribution(evaluations: Sequence[QueryEvaluation]) -> dict[str, int]:
    """Bucket the first-hit relevant event rank across evaluations."""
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
            if item.events_by_item is None
            else item.events_by_item
        )
        rank = next((r for eid, r in ranks.items() if eid in relevant), None)
        buckets[_rank_bucket(rank)] += 1
    return buckets


def _summarize_primary(
    formal: Sequence[QueryEvaluation],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if formal and any(item.primary_metric_value is None for item in formal):
        raise ContractError("successful evaluations must provide primary_metric_value")
    by_name: dict[str, list[float]] = defaultdict(list)
    for item in formal:
        if item.primary_metric_name and item.primary_metric_value is not None:
            by_name[item.primary_metric_name].append(float(item.primary_metric_value))
    primary_scores = [
        {"name": name, "value": _mean(values), "count": len(values), "aggregation": "mean"}
        for name, values in sorted(by_name.items())
    ]
    if not primary_scores:
        primary_score: dict[str, Any] = {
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
    return primary_score, primary_scores


def group_metrics(evaluations: Sequence[QueryEvaluation]) -> dict[str, Any]:
    """Aggregate retrieval, QA, primary score, cache, usage, and latency metrics for one group."""
    cutoffs = {item.top_k for item in evaluations}
    if len(cutoffs) != 1:
        raise ContractError("report group values must share one top_k")
    cutoff = next(iter(cutoffs))
    retrieval = [item for item in evaluations if item.retrieval_succeeded]
    graded_retrieval = [item for item in retrieval if item.provenance_status == "supported"]
    formal = [item for item in evaluations if item.qa_succeeded]
    cost_items = [item for item in evaluations if item.usage_observed]

    primary_score, primary_scores = _summarize_primary(formal)
    status_counts = Counter(item.status for item in evaluations)
    cache_counts = Counter(item.cache_status for item in formal)
    answer_scores = [float(item.answer_score) for item in formal if item.answer_score is not None]
    judge_scores = [float(item.judge_score) for item in formal if item.judge_score is not None]
    judge_passed = [
        1.0 if item.judge_passed else 0.0 for item in formal if item.judge_passed is not None
    ]
    extra: dict[str, list[float]] = defaultdict(list)
    for item in formal:
        for name, value in item.metrics.items():
            extra[name].append(float(value))

    cache_requests = sum(cache_counts.values())
    cache_hit_rate = cache_counts.get("hit", 0) / cache_requests if cache_requests else None
    wall_latency_dist = _distribution(
        [float(item.latency_ms) for item in formal if item.latency_ms is not None]
    )
    upstream_latencies = [
        float(item.upstream_latency_ms)
        for item in formal
        if item.cache_status != "hit" and item.upstream_latency_ms is not None
    ]
    return {
        "status_counts": dict(sorted(status_counts.items())),
        "retrieval_query_count": len(retrieval),
        "qa_query_count": len(formal),
        "formal_query_count": len(formal),
        "graded_retrieval_count": len(graded_retrieval),
        "unavailable_provenance_count": sum(
            item.provenance_status != "supported" for item in retrieval
        ),
        "event_metrics": event_metrics(graded_retrieval, cutoff=cutoff),
        "session_metrics": session_metrics(graded_retrieval, cutoff=cutoff),
        "event_rank_distribution": rank_distribution(graded_retrieval),
        "answer": {"count": len(answer_scores), "mean_score": _mean(answer_scores)},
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
            "upstream_requests": sum(item.upstream_requests for item in cost_items),
        },
        "cache_hit_rate": cache_hit_rate,
        "usage": {
            "observed_query_count": len(cost_items),
            "missing_query_count": len(evaluations) - len(cost_items),
            "prompt_tokens": sum(item.prompt_tokens for item in cost_items),
            "completion_tokens": sum(item.completion_tokens for item in cost_items),
            "total_tokens": sum(item.prompt_tokens + item.completion_tokens for item in cost_items),
        },
        "latency_ms": wall_latency_dist,
        "wall_latency_ms": dict(wall_latency_dist),
        "upstream_latency_ms": _distribution(upstream_latencies),
        "upstream_sample_count": len(upstream_latencies),
        "extra_metrics": {
            name: {"count": len(values), "mean": _mean(values)}
            for name, values in sorted(extra.items())
        },
    }


def summarize_primary_scores(
    evaluations: Sequence[QueryEvaluation],
) -> tuple[Mapping[str, Any], ...]:
    """Summarize primary metric means grouped by (source_id, protocol_id, raw_family)."""
    grouped: dict[tuple[str, str, str], list[QueryEvaluation]] = defaultdict(list)
    for item in evaluations:
        if item.status != "succeeded":
            continue
        grouped[(item.source_id, item.protocol_id, item.raw_family)].append(item)
    result: list[Mapping[str, Any]] = []
    for key in sorted(grouped):
        items = grouped[key]
        names = {item.primary_metric_name for item in items if item.primary_metric_name}
        if len(names) != 1 or any(item.primary_metric_value is None for item in items):
            raise ContractError("successful evaluations must share one explicit primary metric")
        result.append(
            {
                "source_id": key[0],
                "protocol_id": key[1],
                "raw_family": key[2],
                "name": next(iter(names)),
                "value": _mean(
                    [
                        float(item.primary_metric_value)
                        for item in items
                        if item.primary_metric_value is not None
                    ]
                ),
                "count": len(items),
                "aggregation": "mean",
            }
        )
    return tuple(result)


__all__ = [
    "event_metrics",
    "group_metrics",
    "rank_distribution",
    "session_metrics",
    "summarize_primary_scores",
]
