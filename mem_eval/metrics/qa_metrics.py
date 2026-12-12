"""End-to-end QA accuracy metric with pluggable JudgeFn callback."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Protocol

from mem_eval.common.contracts.dataset_types import CaseOutcome, MetricResult

JudgeFn = Callable[[str, str, Sequence[str], Mapping[str, object]], float]


class CutoffJudge(Protocol):
    def score_cutoffs(
        self,
        question: str,
        expected: str,
        contexts: Sequence[str],
        metadata: Mapping[str, object],
        /,
    ) -> Mapping[int, float]: ...


def _by_bucket(scored: Sequence[tuple[CaseOutcome, float]]) -> dict[str, float]:
    totals: dict[str, list[float]] = {}
    for outcome, score in scored:
        label = outcome.metadata.get("bucket", "")
        if not label:
            continue
        acc = totals.setdefault(label, [0.0, 0.0])
        acc[0] += score
        acc[1] += 1.0
    return {f"acc:{label}": total / count for label, (total, count) in totals.items() if count}


def _score_outcome(
    outcome: CaseOutcome, judge: JudgeFn | CutoffJudge
) -> tuple[CaseOutcome, dict[int, float]]:
    metadata: dict[str, object] = {
        **outcome.metadata,
        "context_dates": outcome.context_dates,
        "context_message_dates": outcome.context_message_dates,
        "context_event_dates": outcome.context_event_dates,
        "context_session_ids": outcome.context_session_ids,
    }
    score_cutoffs = getattr(judge, "score_cutoffs", None)
    if callable(score_cutoffs):
        scores = score_cutoffs(
            outcome.query_text,
            outcome.expected_answer,
            outcome.contents,
            metadata,
        )
    else:
        if not callable(judge):
            raise TypeError("judge must be callable or provide score_cutoffs")
        primary = int(outcome.metadata.get("answer_cutoff", len(outcome.contents)))
        scores = {
            primary: judge(
                outcome.query_text,
                outcome.expected_answer,
                outcome.contents,
                metadata,
            )
        }
    return outcome, scores


def qa_accuracy(
    judge: JudgeFn | CutoffJudge | None = None,
    concurrency: int = 1,
) -> Callable[[list[CaseOutcome]], list[MetricResult]]:
    """Build an end-to-end QA accuracy metric callable over CaseOutcomes."""

    def _metric(outcomes: list[CaseOutcome]) -> list[MetricResult]:
        graded = [outcome for outcome in outcomes if outcome.expected_answer]
        if judge is None:
            return [
                MetricResult(
                    "qa_accuracy",
                    0.0,
                    {"skipped": 1.0, "reason": 0.0, "qa_cases": float(len(graded))},
                )
            ]
        if not graded:
            return [MetricResult("qa_accuracy", 0.0, {"qa_cases": 0.0})]
        if concurrency <= 0:
            raise ValueError(f"QA concurrency must be positive, got {concurrency}")

        if concurrency == 1:
            scored = [_score_outcome(outcome, judge) for outcome in graded]
        else:
            with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="qa-eval") as pool:
                scored = list(pool.map(lambda item: _score_outcome(item, judge), graded))

        primary_scored = [
            (
                outcome,
                scores[int(outcome.metadata.get("answer_cutoff", len(outcome.contents)))],
            )
            for outcome, scores in scored
        ]
        detail: dict[str, float] = {"qa_cases": float(len(primary_scored))}
        detail.update(_by_bucket(primary_scored))
        results = [
            MetricResult(
                "qa_accuracy",
                sum(score for _, score in primary_scored) / len(primary_scored),
                detail,
            )
        ]
        all_cutoffs = sorted({cutoff for _, scores in scored for cutoff in scores})
        for cutoff in all_cutoffs:
            cutoff_scored = [
                (outcome, scores[cutoff]) for outcome, scores in scored if cutoff in scores
            ]
            cutoff_detail: dict[str, float] = {"qa_cases": float(len(cutoff_scored))}
            cutoff_detail.update(_by_bucket(cutoff_scored))
            results.append(
                MetricResult(
                    f"qa_accuracy@{cutoff}",
                    sum(score for _, score in cutoff_scored) / len(cutoff_scored),
                    cutoff_detail,
                )
            )
        return results

    return _metric


__all__ = ["JudgeFn", "qa_accuracy"]
