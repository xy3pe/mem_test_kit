#!/usr/bin/env python3
"""Build a compact, lossless GitCode archive from a completed nightly run."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import shutil
import sys
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def score_at(result: dict[str, object], cutoff: str) -> int:
    records = result.get("qa_records") or []
    if len(records) != 1:
        raise ValueError("expected exactly one qa_record")
    cutoffs = records[0].get("cutoffs") or {}
    record = cutoffs.get(cutoff)
    if not isinstance(record, dict) or "score" not in record:
        raise ValueError(f"missing cutoff {cutoff}")
    return int(record["score"])


def verify_gate(exp: Path) -> dict[str, object]:
    if (exp / "EXPERIMENT_FAILED").exists():
        raise ValueError("EXPERIMENT_FAILED exists")
    for marker in ("EXPERIMENT_COMPLETE", "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE"):
        if not (exp / marker).is_file():
            raise ValueError(f"missing completion marker: {marker}")
    summary = load_json(exp / "runtime" / "stage_summary.json")
    if not isinstance(summary, dict):
        raise ValueError("invalid stage summary")
    if (
        summary.get("valid") != 500
        or summary.get("failed")
        or summary.get("invalid")
        or summary.get("missing")
    ):
        raise ValueError("run is not strictly complete 500/500")
    manifest = load_json(exp / "runtime" / "canonical_artifact_manifest.json")
    if not isinstance(manifest, dict) or manifest.get("canonical_samples") != 500:
        raise ValueError("canonical artifact manifest is not 500/500")
    return summary


def package(exp: Path, output: Path) -> None:
    summary = verify_gate(exp)
    if output.exists():
        raise ValueError(f"refusing to overwrite: {output}")
    analysis = output / "analysis"
    memory = output / "memory_units"
    runtime = output / "runtime"
    audit = output / "audit"
    for directory in (analysis, memory, runtime, audit):
        directory.mkdir(parents=True, exist_ok=False)

    sample_dirs: dict[int, Path] = {}
    for path in exp.glob("shards/shard*/samples/s[0-9][0-9][0-9]"):
        sample = int(path.name[1:])
        if sample in sample_dirs:
            raise ValueError(f"duplicate sample directory: {sample}")
        sample_dirs[sample] = path
    missing = sorted(set(range(500)) - set(sample_dirs))
    if missing:
        raise ValueError(f"missing sample directories: {missing}")

    per_sample: list[dict[str, object]] = []
    candidates_total = 0
    persisted_total = 0
    all_path = analysis / "all_500_per_question.jsonl.gz"
    bad_path = analysis / "top50_badcases_full.jsonl.gz"
    candidates_path = memory / "pre_dedup_candidates.jsonl.gz"
    persisted_path = memory / "persisted_memory_units.jsonl.gz"
    retrieval_path = memory / "retrieval_audit.jsonl.gz"

    with (
        gzip.open(all_path, "wt", encoding="utf-8", compresslevel=9) as all_out,
        gzip.open(bad_path, "wt", encoding="utf-8", compresslevel=9) as bad_out,
        gzip.open(candidates_path, "wt", encoding="utf-8", compresslevel=9) as cand_out,
        gzip.open(persisted_path, "wt", encoding="utf-8", compresslevel=9) as mem_out,
        gzip.open(retrieval_path, "wt", encoding="utf-8", compresslevel=9) as ret_out,
    ):
        for sample in range(500):
            sample_dir = sample_dirs[sample]
            if not (sample_dir / "COMPLETE").is_file():
                raise ValueError(f"sample {sample}: COMPLETE missing")
            attempt = int((sample_dir / "canonical_attempt.txt").read_text().strip())
            attempt_dir = sample_dir / f"attempt{attempt}"
            result = load_json(sample_dir / "result.json")
            attempt_manifest = load_json(attempt_dir / "attempt_manifest.json")
            artifact_dir = attempt_dir / "artifacts"
            candidates = load_json(artifact_dir / "pre_dedup_candidates.json")
            persisted = load_json(artifact_dir / "persisted_memory_units.json")
            retrieval = load_json(artifact_dir / "retrieval_audit.json")
            artifact_manifest = load_json(artifact_dir / "artifact_manifest.json")
            if not all(isinstance(item, dict) for item in (result, attempt_manifest, candidates, persisted, retrieval, artifact_manifest)):
                raise ValueError(f"sample {sample}: malformed canonical artifact")

            query_id = attempt_manifest.get("query_id")
            scores = {cutoff: score_at(result, cutoff) for cutoff in ("10", "20", "50")}
            row = {
                "sample": sample,
                "query_id": query_id,
                "canonical_attempt": attempt,
                "result": result,
                "attempt_manifest": attempt_manifest,
            }
            all_out.write(json.dumps(row, ensure_ascii=False) + "\n")
            if scores["50"] == 0:
                bad_out.write(json.dumps(row, ensure_ascii=False) + "\n")

            for stream, kind, payload in (
                (cand_out, "pre_dedup_candidates", candidates),
                (mem_out, "persisted_memory_units", persisted),
                (ret_out, "retrieval_audit", retrieval),
            ):
                stream.write(
                    json.dumps(
                        {
                            "sample": sample,
                            "query_id": query_id,
                            "canonical_attempt": attempt,
                            "kind": kind,
                            "payload": payload,
                            "artifact_manifest": artifact_manifest,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

            candidate_count = int(
                candidates.get("candidate_count") or candidates.get("count") or 0
            )
            persisted_count = int(persisted.get("count") or 0)
            candidates_total += candidate_count
            persisted_total += persisted_count
            per_sample.append(
                {
                    "sample": sample,
                    "query_id": query_id,
                    "canonical_attempt": attempt,
                    "top10_score": scores["10"],
                    "top20_score": scores["20"],
                    "top50_score": scores["50"],
                    "pre_dedup_candidate_count": candidate_count,
                    "persisted_memory_unit_count": persisted_count,
                }
            )

    with (memory / "per_sample_summary.csv").open(
        "w", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=list(per_sample[0]))
        writer.writeheader()
        writer.writerows(per_sample)

    memory_summary = {
        "canonical_samples": 500,
        "pre_dedup_candidates_total": candidates_total,
        "persisted_memory_units_total": persisted_total,
        "source": "exact canonical JSON artifacts captured during evaluation",
        "content_truncated": False,
    }
    write_json(memory / "summary.json", memory_summary)
    write_json(
        analysis / "summary.json",
        {
            "valid": summary.get("valid"),
            "correct_at_10": summary.get("correct_at_10"),
            "accuracy_at_10": summary.get("accuracy_at_10"),
            "correct_at_20": summary.get("correct_at_20"),
            "accuracy_at_20": summary.get("accuracy_at_20"),
            "correct_at_50": summary.get("correct_at_50"),
            "accuracy_at_50": summary.get("accuracy_at_50"),
            "by_question_type": summary.get("by_question_type"),
            "metric_means": summary.get("metric_means"),
            "memory_retrieval_e2e_wall_ms": summary.get(
                "memory_retrieval_e2e_wall_ms"
            ),
            "storage_recall_wall_ms": summary.get("storage_recall_wall_ms"),
            "memory_units": memory_summary,
        },
    )

    runtime_names = (
        "stage_summary.json",
        "manifest.txt",
        "code_hashes.txt",
        "final_hashes.txt",
        "canonical_artifact_manifest.json",
        "extract_chat_metrics.json",
        "answer_judge_chat_metrics.json",
        "cloud_bge_metrics.json",
        "reasoning_mode_probe.json",
    )
    for name in runtime_names:
        source = exp / "runtime" / name
        if source.is_file():
            shutil.copy2(source, runtime / name)
    for marker in ("EXPERIMENT_COMPLETE", "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE"):
        shutil.copy2(exp / marker, output / marker)

    verification = {
        "valid": 500,
        "failed": [],
        "invalid": [],
        "missing": [],
        "canonical_artifact_samples": 500,
        "completion_markers": [
            "EXPERIMENT_COMPLETE",
            "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE",
        ],
        "experiment_failed_absent": True,
    }
    write_json(audit / "completion_verification.json", verification)

    def metric(cutoff: int) -> tuple[object, float]:
        correct = summary.get(f"correct_at_{cutoff}")
        accuracy = float(summary.get(f"accuracy_at_{cutoff}") or 0.0) * 100
        return correct, accuracy

    t10 = metric(10)
    t20 = metric(20)
    t50 = metric(50)
    (output / "README.md").write_text(
        f"""# Mem2.0 LongMemEval-S-cleaned full-haystack nightly result

Source result: `{exp}`

| Cutoff | Correct | Accuracy |
|---|---:|---:|
| Top10 | {t10[0]}/500 | {t10[1]:.2f}% |
| Top20 | {t20[0]}/500 | {t20[1]:.2f}% |
| Top50 | {t50[0]}/500 | {t50[1]:.2f}% |

This archive passed the strict 500/500 completion gate. It contains full canonical
per-question results, every Top50 badcase, exact untruncated pre-dedup candidates,
exact persisted MemoryUnits, retrieval audits, latency summaries, manifests, and hashes.

- `analysis/all_500_per_question.jsonl.gz`: all canonical results.
- `analysis/top50_badcases_full.jsonl.gz`: complete Top50 failures.
- `memory_units/pre_dedup_candidates.jsonl.gz`: exact extraction candidates.
- `memory_units/persisted_memory_units.jsonl.gz`: exact units after Mem2 write/evolution.
- `memory_units/retrieval_audit.jsonl.gz`: exact retrieval evidence for every sample.
- `runtime/`: protocol, code hashes, service metrics, and canonical manifest.
- `audit/completion_verification.json`: archive gate evidence.
""",
        encoding="utf-8",
    )

    files = sorted(
        path
        for path in output.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS"
    )
    with (output / "SHA256SUMS").open("w", encoding="utf-8") as handle:
        for path in files:
            handle.write(f"{sha256_file(path)}  {path.relative_to(output).as_posix()}\n")


def main() -> int:
    if len(sys.argv) != 3:
        print(f"usage: {sys.argv[0]} EXP_DIR OUTPUT_DIR", file=sys.stderr)
        return 2
    package(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
