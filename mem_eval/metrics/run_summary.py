"""Build formal stage summary from canonical sample projections and a task sequence."""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json

_REPORTED_CUTOFFS = (10, 20, 50)


def distribution(values: Sequence[float]) -> dict[str, float | int | None]:
    """Return count/avg/p50/p95/p99/min/max summary for numeric values."""
    vals = list(values)
    return {
        "count": len(vals),
        "avg": statistics.fmean(vals) if vals else None,
        "p50": statistics.median(vals) if vals else None,
        "p95": (
            statistics.quantiles(vals, n=100, method="inclusive")[94]
            if len(vals) >= 2
            else (vals[0] if vals else None)
        ),
        "p99": (
            statistics.quantiles(vals, n=100, method="inclusive")[98]
            if len(vals) >= 2
            else (vals[0] if vals else None)
        ),
        "min": min(vals) if vals else None,
        "max": max(vals) if vals else None,
    }


def _validate_sample_projection(result_path: Path) -> tuple[dict[str, Any], float, float, float]:
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    records = payload.get("qa_records", [])
    protocol = payload.get("evaluation_protocol", {})
    record = records[0] if isinstance(records, list) and len(records) == 1 else {}
    valid_structure = (
        payload.get("dataset") == "longmemeval"
        and payload.get("n_queries") == 1
        and len(payload.get("cases", [])) == 1
        and len(records) == 1
        and isinstance(payload.get("metrics"), dict)
        and bool(str(record.get("model_answer", "")).strip())
        and isinstance(record.get("judge_parsed"), bool)
        and protocol.get("granularity") == "dialogue_turn"
        and protocol.get("chunk_size") == 1024
    )
    if not valid_structure:
        raise ValueError("canonical structure mismatch")
    case_retrieval_e2e = payload["cases"][0].get("memory_retrieval_e2e_wall_ms")
    case_storage_recall = payload["cases"][0].get("storage_recall_wall_ms")
    if not isinstance(case_retrieval_e2e, (int, float)) or case_retrieval_e2e <= 0:
        raise ValueError("missing positive per-case memory_retrieval_e2e_wall_ms")
    if not isinstance(case_storage_recall, (int, float)) or case_storage_recall <= 0:
        raise ValueError("missing positive per-case storage_recall_wall_ms")

    sample_dir = result_path.parent
    canonical_attempt = int(
        (sample_dir / "canonical_attempt.txt").read_text(encoding="utf-8").strip()
    )
    attempt_manifest = json.loads(
        (sample_dir / f"attempt{canonical_attempt}" / "attempt_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    persisted_count = attempt_manifest.get("persisted_memory_unit_count")
    if not isinstance(persisted_count, int) or persisted_count <= 0:
        raise ValueError("missing positive persisted MemoryUnit count")
    return (
        payload,
        float(case_retrieval_e2e),
        float(case_storage_recall),
        float(persisted_count),
    )


def _classify_samples(
    exp: Path,
    target_samples: set[int],
    tasks: Sequence[Any],
) -> tuple[
    dict[int, dict[str, Any]],
    list[dict[str, Any]],
    list[int],
    list[int],
    list[float],
    list[float],
    list[float],
]:
    tasks_by_sample: dict[int, list[Any]] = defaultdict(list)
    for task in tasks:
        if getattr(task, "kind", None) == "longmemeval.sample":
            tasks_by_sample[task.sample_id].append(task)

    valid: dict[int, dict[str, Any]] = {}
    invalid: list[dict[str, Any]] = []
    failed: list[int] = []
    blocked: list[int] = []
    retrieval_e2e_values: list[float] = []
    storage_recall_values: list[float] = []
    persisted_counts: list[float] = []

    for sample in sorted(target_samples):
        sample_tasks = tasks_by_sample.get(sample, [])
        if any(task.status == "blocked" for task in sample_tasks):
            blocked.append(sample)
            continue
        if not any(task.status == "succeeded" for task in sample_tasks):
            if any(
                task.status in {"queued", "running", "pending_verification"}
                for task in sample_tasks
            ):
                continue
            failed.append(sample)
            continue
        result_path = exp / "samples" / f"s{sample:03d}" / "result.json"
        if not result_path.is_file():
            invalid.append(
                {
                    "sample": sample,
                    "reason": "succeeded task has no result projection",
                    "path": str(result_path),
                }
            )
            continue
        try:
            payload, e2e_ms, recall_ms, persisted = _validate_sample_projection(result_path)
            valid[sample] = payload
            retrieval_e2e_values.append(e2e_ms)
            storage_recall_values.append(recall_ms)
            persisted_counts.append(persisted)
        except Exception as exc:
            invalid.append({"sample": sample, "reason": str(exc), "path": str(result_path)})

    return (
        valid,
        invalid,
        failed,
        blocked,
        retrieval_e2e_values,
        storage_recall_values,
        persisted_counts,
    )


def summarize_run(
    experiment_root: str | Path,
    data_path: str | Path,
    sample_ids: tuple[int, ...],
    run_id: str,
    *,
    tasks: Sequence[Any],
) -> dict[str, Any]:
    """Summarize canonical LongMemEval sample projections without importing RunStore."""
    _ = run_id
    exp = Path(experiment_root)
    dataset = json.loads(Path(data_path).read_text(encoding="utf-8"))
    target_samples = set(sample_ids)
    (
        valid,
        invalid,
        failed,
        blocked,
        retrieval_e2e_values,
        storage_recall_values,
        persisted_counts,
    ) = _classify_samples(exp, target_samples, tasks)

    by_type: dict[str, dict[int | str, int]] = defaultdict(
        lambda: {10: 0, 20: 0, 50: 0, "valid": 0}
    )
    metric_values: dict[str, list[float]] = defaultdict(list)
    context_chars: dict[int, list[int]] = {cutoff: [] for cutoff in _REPORTED_CUTOFFS}
    correct = {cutoff: 0 for cutoff in _REPORTED_CUTOFFS}

    for sample, payload in sorted(valid.items()):
        qtype = str(dataset[sample].get("question_type", ""))
        record = payload["qa_records"][0]
        bucket = by_type[qtype]
        bucket["valid"] += 1
        for cutoff in _REPORTED_CUTOFFS:
            cutoff_record = record["cutoffs"][str(cutoff)]
            score = int(float(cutoff_record.get("score", 0)) >= 1.0)
            correct[cutoff] += score
            bucket[cutoff] += score
            context_chars[cutoff].append(int(cutoff_record.get("context_chars", 0)))
        for name, value in payload["metrics"].items():
            if isinstance(value, dict) and isinstance(value.get("value"), (int, float)):
                metric_values[name].append(float(value["value"]))

    n_valid = len(valid)
    cutoff_metrics: dict[str, Any] = {}
    for cutoff in _REPORTED_CUTOFFS:
        cutoff_metrics[f"correct_at_{cutoff}"] = correct[cutoff]
        cutoff_metrics[f"accuracy_at_{cutoff}"] = correct[cutoff] / n_valid if n_valid else None

    by_question_type: dict[str, dict[str, Any]] = {}
    for key, values in sorted(by_type.items()):
        entry: dict[str, Any] = {"valid": values["valid"]}
        for cutoff in _REPORTED_CUTOFFS:
            entry[f"correct_at_{cutoff}"] = values[cutoff]
            entry[f"accuracy_at_{cutoff}"] = values[cutoff] / values["valid"]
        by_question_type[key] = entry

    summary: dict[str, Any] = {
        "valid": n_valid,
        "target_samples": sorted(target_samples),
        "missing": sorted(target_samples - set(valid) - set(failed) - set(blocked)),
        "failed": sorted(failed),
        "blocked": sorted(blocked),
        "invalid": invalid,
        **cutoff_metrics,
        "by_question_type": by_question_type,
        "metric_means": {
            key: statistics.fmean(values) for key, values in sorted(metric_values.items()) if values
        },
        "memory_retrieval_e2e_wall_ms": distribution(retrieval_e2e_values),
        "storage_recall_wall_ms": distribution(storage_recall_values),
        "persisted_memory_units_per_sample": {
            **distribution(persisted_counts),
            "total": int(sum(persisted_counts)),
        },
        "context_chars": {
            f"mean_at_{cutoff}": (
                statistics.fmean(context_chars[cutoff]) if context_chars[cutoff] else None
            )
            for cutoff in _REPORTED_CUTOFFS
        },
    }
    atomic_write_json(exp / "runtime" / "stage_summary.json", summary)
    return summary


__all__ = ["distribution", "summarize_run"]
