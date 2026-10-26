"""Build the formal stage summary from RunStore and canonical sample projections."""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping

from ..storage.run_store import RunStore


def distribution(values: list[float]) -> dict[str, float | int | None]:
    return {
        "count": len(values),
        "avg": statistics.fmean(values) if values else None,
        "p50": statistics.median(values) if values else None,
        "p95": (
            statistics.quantiles(values, n=100, method="inclusive")[94]
            if len(values) >= 2
            else (values[0] if values else None)
        ),
        "p99": (
            statistics.quantiles(values, n=100, method="inclusive")[98]
            if len(values) >= 2
            else (values[0] if values else None)
        ),
        "min": min(values) if values else None,
        "max": max(values) if values else None,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def summarize_run(
    experiment_root: str | Path,
    data_path: str | Path,
    sample_ids: tuple[int, ...],
    run_id: str,
) -> dict[str, Any]:
    exp = Path(experiment_root)
    dataset = json.loads(Path(data_path).read_text(encoding="utf-8"))
    target_samples = set(sample_ids)
    reported_cutoffs = (10, 20, 50)
    by_type: dict[str, dict[int | str, int]] = defaultdict(
        lambda: {10: 0, 20: 0, 50: 0, "valid": 0}
    )
    valid: dict[int, dict[str, Any]] = {}
    invalid: list[dict[str, Any]] = []
    failed: list[int] = []
    blocked: list[int] = []
    metric_values: dict[str, list[float]] = defaultdict(list)
    retrieval_e2e_values: list[float] = []
    storage_recall_values: list[float] = []
    persisted_memory_unit_counts: list[float] = []
    context_chars: dict[int, list[int]] = {
        cutoff: [] for cutoff in reported_cutoffs
    }

    store = RunStore(exp / "runtime" / "run_store.sqlite3")
    tasks_by_sample: dict[int, list[Any]] = defaultdict(list)
    for task in store.list_tasks(run_id):
        if task.kind == "longmemeval.sample":
            tasks_by_sample[task.sample_id].append(task)

    for sample in sorted(target_samples):
        tasks = tasks_by_sample.get(sample, [])
        if any(task.status == "blocked" for task in tasks):
            blocked.append(sample)
            continue
        if not any(task.status == "succeeded" for task in tasks):
            if any(
                task.status in {"queued", "running", "pending_verification"}
                for task in tasks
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
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            records = payload.get("qa_records", [])
            protocol = payload.get("evaluation_protocol", {})
            record = records[0] if isinstance(records, list) and len(records) == 1 else {}
            if not (
                payload.get("dataset") == "longmemeval"
                and payload.get("n_queries") == 1
                and len(payload.get("cases", [])) == 1
                and len(records) == 1
                and isinstance(payload.get("metrics"), dict)
                and bool(str(record.get("model_answer", "")).strip())
                and isinstance(record.get("judge_parsed"), bool)
                and protocol.get("granularity") == "dialogue_turn"
                and protocol.get("chunk_size") == 1024
            ):
                raise ValueError("canonical structure mismatch")
            case_retrieval_e2e = payload["cases"][0].get(
                "memory_retrieval_e2e_wall_ms"
            )
            case_storage_recall = payload["cases"][0].get(
                "storage_recall_wall_ms"
            )
            if (
                not isinstance(case_retrieval_e2e, (int, float))
                or case_retrieval_e2e <= 0
            ):
                raise ValueError(
                    "missing positive per-case memory_retrieval_e2e_wall_ms"
                )
            if (
                not isinstance(case_storage_recall, (int, float))
                or case_storage_recall <= 0
            ):
                raise ValueError(
                    "missing positive per-case storage_recall_wall_ms"
                )
            sample_dir = result_path.parent
            canonical_attempt = int(
                (sample_dir / "canonical_attempt.txt").read_text().strip()
            )
            attempt_manifest = json.loads(
                (
                    sample_dir
                    / f"attempt{canonical_attempt}"
                    / "attempt_manifest.json"
                ).read_text(encoding="utf-8")
            )
            persisted_count = attempt_manifest.get(
                "persisted_memory_unit_count"
            )
            if not isinstance(persisted_count, int) or persisted_count <= 0:
                raise ValueError(
                    "missing positive persisted MemoryUnit count"
                )
            valid[sample] = payload
            retrieval_e2e_values.append(float(case_retrieval_e2e))
            storage_recall_values.append(float(case_storage_recall))
            persisted_memory_unit_counts.append(float(persisted_count))
        except Exception as exc:
            invalid.append(
                {
                    "sample": sample,
                    "reason": str(exc),
                    "path": str(result_path),
                }
            )

    correct = {cutoff: 0 for cutoff in reported_cutoffs}
    for sample, payload in sorted(valid.items()):
        qtype = str(dataset[sample].get("question_type", ""))
        record = payload["qa_records"][0]
        bucket = by_type[qtype]
        bucket["valid"] += 1
        for cutoff in reported_cutoffs:
            cutoff_record = record["cutoffs"][str(cutoff)]
            score = int(float(cutoff_record.get("score", 0)) >= 1.0)
            correct[cutoff] += score
            bucket[cutoff] += score
            context_chars[cutoff].append(
                int(cutoff_record.get("context_chars", 0))
            )
        for name, value in payload["metrics"].items():
            if isinstance(value, dict) and isinstance(
                value.get("value"), (int, float)
            ):
                metric_values[name].append(float(value["value"]))

    n = len(valid)
    summary: dict[str, Any] = {
        "valid": n,
        "target_samples": sorted(target_samples),
        "missing": sorted(
            target_samples - set(valid) - set(failed) - set(blocked)
        ),
        "failed": sorted(failed),
        "blocked": sorted(blocked),
        "invalid": invalid,
        **{
            key: value
            for cutoff in reported_cutoffs
            for key, value in (
                (f"correct_at_{cutoff}", correct[cutoff]),
                (f"accuracy_at_{cutoff}", correct[cutoff] / n if n else None),
            )
        },
        "by_question_type": {
            key: {
                "valid": values["valid"],
                **{
                    metric: value
                    for cutoff in reported_cutoffs
                    for metric, value in (
                        (f"correct_at_{cutoff}", values[cutoff]),
                        (
                            f"accuracy_at_{cutoff}",
                            values[cutoff] / values["valid"],
                        ),
                    )
                },
            }
            for key, values in sorted(by_type.items())
        },
        "metric_means": {
            key: statistics.fmean(values)
            for key, values in sorted(metric_values.items())
            if values
        },
        "memory_retrieval_e2e_wall_ms": distribution(retrieval_e2e_values),
        "storage_recall_wall_ms": distribution(storage_recall_values),
        "persisted_memory_units_per_sample": {
            **distribution(persisted_memory_unit_counts),
            "total": int(sum(persisted_memory_unit_counts)),
        },
        "context_chars": {
            f"mean_at_{cutoff}": (
                statistics.fmean(context_chars[cutoff])
                if context_chars[cutoff]
                else None
            )
            for cutoff in reported_cutoffs
        },
    }
    _atomic_write_json(exp / "runtime" / "stage_summary.json", summary)
    return summary


__all__ = ["distribution", "summarize_run"]
