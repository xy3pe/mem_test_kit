#!/usr/bin/env python3
from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path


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


def main() -> int:
    exp = Path(sys.argv[1])
    dataset = json.loads(
        Path(sys.argv[2]).read_text(encoding="utf-8")
    )
    target_samples = (
        {int(line) for line in Path(sys.argv[3]).read_text().splitlines() if line.strip()}
        if len(sys.argv) > 3
        else set(range(500))
    )
    reported_cutoffs = (10, 20, 50)
    by_type: dict[str, dict[int | str, int]] = defaultdict(
        lambda: {10: 0, 20: 0, 50: 0, "valid": 0}
    )
    valid: dict[int, dict] = {}
    invalid: list[dict] = []
    failed: list[int] = []
    metric_values: dict[str, list[float]] = defaultdict(list)
    retrieval_e2e_values: list[float] = []
    storage_recall_values: list[float] = []
    persisted_memory_unit_counts: list[float] = []
    context_chars: dict[int, list[int]] = {cutoff: [] for cutoff in reported_cutoffs}

    for sample in sorted(target_samples):
        paths = list(exp.glob(f"shards/shard*/samples/s{sample:03d}/result.json"))
        if not paths:
            if list(exp.glob(f"shards/shard*/samples/s{sample:03d}/FAILED")):
                failed.append(sample)
            continue
        if len(paths) != 1:
            invalid.append({"sample": sample, "reason": "duplicate", "paths": [str(p) for p in paths]})
            continue
        try:
            payload = json.loads(paths[0].read_text(encoding="utf-8"))
            records = payload.get("qa_records", [])
            protocol = payload.get("evaluation_protocol", {})
            record = records[0] if len(records) == 1 else {}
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
            case_storage_recall = payload["cases"][0].get("storage_recall_wall_ms")
            if (
                not isinstance(case_retrieval_e2e, (int, float))
                or case_retrieval_e2e <= 0
            ):
                raise ValueError("missing positive per-case memory_retrieval_e2e_wall_ms")
            if (
                not isinstance(case_storage_recall, (int, float))
                or case_storage_recall <= 0
            ):
                raise ValueError("missing positive per-case storage_recall_wall_ms")
            sample_dir = paths[0].parent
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
            persisted_count = attempt_manifest.get("persisted_memory_unit_count")
            if not isinstance(persisted_count, int) or persisted_count <= 0:
                raise ValueError("missing positive persisted MemoryUnit count")
            valid[sample] = payload
            retrieval_e2e_values.append(float(case_retrieval_e2e))
            storage_recall_values.append(float(case_storage_recall))
            persisted_memory_unit_counts.append(float(persisted_count))
        except Exception as exc:
            invalid.append({"sample": sample, "reason": str(exc), "path": str(paths[0])})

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
            context_chars[cutoff].append(int(cutoff_record.get("context_chars", 0)))
        for name, value in payload["metrics"].items():
            if isinstance(value, dict) and isinstance(value.get("value"), (int, float)):
                metric_values[name].append(float(value["value"]))

    n = len(valid)
    summary = {
        "valid": n,
        "target_samples": sorted(target_samples),
        "missing": sorted(target_samples - set(valid) - set(failed)),
        "failed": sorted(failed),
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
                        (f"accuracy_at_{cutoff}", values[cutoff] / values["valid"]),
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
                statistics.fmean(context_chars[cutoff]) if context_chars[cutoff] else None
            )
            for cutoff in reported_cutoffs
        },
    }
    runtime = exp / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "stage_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
