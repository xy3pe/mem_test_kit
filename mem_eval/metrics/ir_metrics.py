"""Deterministic IR ranking metrics: Recall@k, Precision@k, MRR, nDCG@k, MAP."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence

from mem_eval.common.contracts.dataset_types import CaseOutcome, MetricResult


def recall_at_k(ranked: Sequence[str], relevant: set[str], k: int) -> float:
    """Fraction of relevant unit IDs retrieved in the top-k ranked items."""
    if not relevant:
        return 0.0
    hit = sum(1 for uid in ranked[:k] if uid in relevant)
    return hit / len(relevant)


def precision_at_k(ranked: Sequence[str], relevant: set[str], k: int) -> float:
    """Fraction of top-k ranked items that are relevant."""
    if k <= 0:
        return 0.0
    hit = sum(1 for uid in ranked[:k] if uid in relevant)
    return hit / k


def reciprocal_rank(ranked: Sequence[str], relevant: set[str]) -> float:
    """Reciprocal rank of the first relevant item, or 0.0 if absent."""
    for idx, uid in enumerate(ranked):
        if uid in relevant:
            return 1.0 / (idx + 1)
    return 0.0


def average_precision(ranked: Sequence[str], relevant: set[str]) -> float:
    """Binary average precision over ``ranked`` against ``relevant``."""
    if not relevant:
        return 0.0
    hits = 0
    acc = 0.0
    for idx, uid in enumerate(ranked):
        if uid in relevant:
            hits += 1
            acc += hits / (idx + 1)
    return acc / len(relevant)


def ndcg_at_k(ranked: Sequence[str], relevant: set[str], k: int) -> float:
    """Normalized discounted cumulative gain at ``k`` for binary relevance."""
    dcg = sum(1.0 / math.log2(idx + 2) for idx, uid in enumerate(ranked[:k]) if uid in relevant)
    ideal = sum(1.0 / math.log2(idx + 2) for idx in range(min(len(relevant), k)))
    return dcg / ideal if ideal else 0.0


def evidence_source_recall_at_k(
    ranked: Sequence[str],
    relevant_key_unit_ids: dict[str, list[str]],
    k: int,
) -> float:
    """Measure logical evidence-source coverage rather than derived-unit coverage."""
    if not relevant_key_unit_ids:
        return 0.0
    returned = set(ranked[:k])
    hits = sum(1 for unit_ids in relevant_key_unit_ids.values() if returned.intersection(unit_ids))
    return hits / len(relevant_key_unit_ids)


def _macro(graded: list[CaseOutcome], fn: Callable[[CaseOutcome], float]) -> float:
    if not graded:
        return 0.0
    return sum(fn(outcome) for outcome in graded) / len(graded)


def _cutoff_results(
    graded: list[CaseOutcome],
    source_graded: list[CaseOutcome],
    k: int,
) -> list[MetricResult]:
    detail = {"graded_queries": float(len(graded))}
    source_detail = {"graded_queries": float(len(source_graded))}
    return [
        MetricResult(
            f"recall@{k}",
            _macro(
                graded,
                lambda item: recall_at_k(item.ranked_unit_ids, item.relevant_unit_ids, k),
            ),
            dict(detail),
        ),
        MetricResult(
            f"precision@{k}",
            _macro(
                graded,
                lambda item: precision_at_k(item.ranked_unit_ids, item.relevant_unit_ids, k),
            ),
            dict(detail),
        ),
        MetricResult(
            f"ndcg@{k}",
            _macro(
                graded,
                lambda item: ndcg_at_k(item.ranked_unit_ids, item.relevant_unit_ids, k),
            ),
            dict(detail),
        ),
        MetricResult(
            f"evidence_source_recall@{k}",
            _macro(
                source_graded,
                lambda item: evidence_source_recall_at_k(
                    item.ranked_unit_ids, item.relevant_key_unit_ids, k
                ),
            ),
            dict(source_detail),
        ),
    ]


def ir_metrics(
    ks: Sequence[int] = (1, 3, 5, 10),
) -> Callable[[list[CaseOutcome]], list[MetricResult]]:
    """Build an IR metrics suite callable over a list of CaseOutcomes."""

    def _metric(outcomes: list[CaseOutcome]) -> list[MetricResult]:
        graded = [outcome for outcome in outcomes if outcome.relevant_unit_ids]
        source_graded = [outcome for outcome in outcomes if outcome.relevant_key_unit_ids]
        detail = {"graded_queries": float(len(graded))}
        results: list[MetricResult] = []
        for k in ks:
            results.extend(_cutoff_results(graded, source_graded, k))
        results.append(
            MetricResult(
                "mrr",
                _macro(
                    graded,
                    lambda item: reciprocal_rank(item.ranked_unit_ids, item.relevant_unit_ids),
                ),
                dict(detail),
            )
        )
        results.append(
            MetricResult(
                "map",
                _macro(
                    graded,
                    lambda item: average_precision(item.ranked_unit_ids, item.relevant_unit_ids),
                ),
                dict(detail),
            )
        )
        return results

    return _metric


__all__ = [
    "average_precision",
    "evidence_source_recall_at_k",
    "ir_metrics",
    "ndcg_at_k",
    "precision_at_k",
    "recall_at_k",
    "reciprocal_rank",
]
