"""Read-only feasibility analysis and CLI for a future dedup response cache."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.engine.dedup_analysis import (
    DEDUP_STAGES,
    AuditAttempt,
    load_audits,
    normalize_dedup_request,
    read_jsonl,
    text_or_empty,
    validate_capture_row,
)

_DECISION_THRESHOLD = 0.30
_MIN_RUNS_WITH_CAPTURE = 2


def _run_directories(root: Path) -> list[Path]:
    resolved = root.expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"input is not a directory: {resolved}")
    if (resolved / "samples").is_dir():
        return [resolved]
    runs = sorted(
        path for path in resolved.iterdir() if path.is_dir() and (path / "samples").is_dir()
    )
    if not runs:
        raise ValueError(f"no LongMemEval run directories found under: {resolved}")
    return runs


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return round(numerator / denominator, 6)


def _reuse_stats(keys_by_run: list[list[str]]) -> dict[str, Any]:
    prior_keys: set[str] = set()
    all_keys: set[str] = set()
    total = 0
    within_run_duplicates = 0
    cross_run_reused = 0
    per_run: list[dict[str, Any]] = []
    for keys in keys_by_run:
        seen_in_run: set[str] = set()
        unique_in_run: set[str] = set()
        run_cross_run_reused = 0
        run_within_duplicates = 0
        for key in keys:
            total += 1
            all_keys.add(key)
            unique_in_run.add(key)
            if key in seen_in_run:
                within_run_duplicates += 1
                run_within_duplicates += 1
            if key in prior_keys:
                cross_run_reused += 1
                run_cross_run_reused += 1
            seen_in_run.add(key)
        per_run.append(
            {
                "attempts": len(keys),
                "unique_keys": len(unique_in_run),
                "within_run_duplicate_attempts": run_within_duplicates,
                "cross_run_reused_attempts": run_cross_run_reused,
            }
        )
        prior_keys.update(unique_in_run)
    return {
        "attempts": total,
        "unique_keys": len(all_keys),
        "within_run_duplicate_attempts": within_run_duplicates,
        "cross_run_reused_attempts": cross_run_reused,
        "cross_run_savings_ratio": _ratio(cross_run_reused, total),
        "runs": per_run,
    }


def _prompt_versions(attempts: Iterable[AuditAttempt]) -> dict[str, Any]:
    grouped: dict[str, Counter[str]] = {
        stage.value: Counter() for stage in sorted(DEDUP_STAGES, key=lambda item: item.value)
    }
    missing: Counter[str] = Counter()
    for attempt in attempts:
        if attempt.cacheable and attempt.system_context_sha256:
            grouped[attempt.stage.value][attempt.system_context_sha256] += 1
        elif attempt.cacheable:
            missing[attempt.stage.value] += 1
    return {
        stage: {
            "distinct_system_context_hashes": len(counts),
            "counts": dict(sorted(counts.items())),
            "missing_system_context_hashes": missing[stage],
        }
        for stage, counts in grouped.items()
    }


@dataclass
class _CaptureAccumulator:
    run_count: int
    files: int = 0
    rows: int = 0
    malformed_rows: int = 0
    invalid_rows: int = 0
    valid_rows: int = 0
    invalid_reasons: Counter[str] = field(default_factory=Counter)
    runs_with_any: set[str] = field(default_factory=set)
    runs_with_valid: set[str] = field(default_factory=set)
    by_stage: Counter[str] = field(default_factory=Counter)
    valid_by_stage: Counter[str] = field(default_factory=Counter)
    candidate_counts: Counter[int] = field(default_factory=Counter)
    existing_counts: Counter[int] = field(default_factory=Counter)
    seen_capture_ids: set[tuple[str, str, str]] = field(default_factory=set)
    valid_by_run: list[list[str]] = field(init=False)
    outputs_by_shadow_key: dict[str, set[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.valid_by_run = [[] for _ in range(self.run_count)]

    def to_summary(self) -> dict[str, Any]:
        return {
            "files": self.files,
            "rows": self.rows,
            "malformed_rows": self.malformed_rows,
            "valid_rows": self.valid_rows,
            "invalid_rows": self.invalid_rows,
            "runs_with_any_capture": len(self.runs_with_any),
            "runs_with_valid_capture": len(self.runs_with_valid),
            "by_stage": dict(sorted(self.by_stage.items())),
            "valid_by_stage": dict(sorted(self.valid_by_stage.items())),
            "candidate_count_distribution": {
                str(key): value for key, value in sorted(self.candidate_counts.items())
            },
            "existing_count_distribution": {
                str(key): value for key, value in sorted(self.existing_counts.items())
            },
            "invalid_reasons": dict(sorted(self.invalid_reasons.items())),
        }


def _summarize_raw_audits(
    run_dirs: list[Path],
) -> tuple[dict[str, Any], dict[Path, list[AuditAttempt]]]:
    all_attempts: list[AuditAttempt] = []
    attempts_by_run: list[list[AuditAttempt]] = []
    audits_by_path: dict[Path, list[AuditAttempt]] = {}
    malformed_audit_rows = 0
    invalid_audit_rows = 0
    audit_files = 0

    for run_dir in run_dirs:
        attempts, by_path, malformed, invalid = load_audits(run_dir)
        audit_files += len(list(run_dir.glob("samples/s*/attempt*/api_audit.jsonl")))
        all_attempts.extend(attempts)
        attempts_by_run.append(attempts)
        audits_by_path.update(by_path)
        malformed_audit_rows += malformed
        invalid_audit_rows += invalid

    raw_keys_by_run = [
        [f"{attempt.stage.value}:{attempt.input_sha256}" for attempt in attempts]
        for attempts in attempts_by_run
    ]
    raw = _reuse_stats(raw_keys_by_run)
    raw["audit_files"] = audit_files
    raw["malformed_rows"] = malformed_audit_rows
    raw["invalid_rows"] = invalid_audit_rows
    raw["cacheable_attempts"] = sum(1 for attempt in all_attempts if attempt.cacheable)
    raw["by_stage"] = {}
    for stage in sorted(DEDUP_STAGES, key=lambda item: item.value):
        stage_keys = [
            [
                f"{attempt.stage.value}:{attempt.input_sha256}"
                for attempt in attempts
                if attempt.stage == stage
            ]
            for attempts in attempts_by_run
        ]
        stage_stats = _reuse_stats(stage_keys)
        stage_attempts = [attempt for attempt in all_attempts if attempt.stage == stage]
        stage_stats["cacheable_attempts"] = sum(
            1 for attempt in stage_attempts if attempt.cacheable
        )
        raw["by_stage"][stage.value] = stage_stats
    raw["prompt_versions"] = _prompt_versions(all_attempts)
    return raw, audits_by_path


def _process_capture_file(
    acc: _CaptureAccumulator,
    run_index: int,
    run_name: str,
    capture_path: Path,
    audit_rows: list[AuditAttempt],
) -> None:
    rows, malformed = read_jsonl(capture_path)
    acc.malformed_rows += malformed
    if malformed or rows:
        acc.runs_with_any.add(run_name)
    for row in rows:
        acc.rows += 1
        stage_text = text_or_empty(row.get("stage"))
        acc.by_stage[stage_text or "unknown"] += 1
        error, metadata = validate_capture_row(row, run_id=run_name, audit_rows=audit_rows)
        capture_id = (run_name, stage_text, text_or_empty(row.get("business_attempt_id")))
        if not error and capture_id in acc.seen_capture_ids:
            error = "duplicate_capture"
        if error or metadata is None:
            acc.invalid_rows += 1
            acc.invalid_reasons[error.split(":", 1)[0]] += 1
            continue
        acc.seen_capture_ids.add(capture_id)
        acc.valid_rows += 1
        acc.runs_with_valid.add(run_name)
        stage = metadata["stage"]
        acc.valid_by_stage[stage.value] += 1
        acc.candidate_counts[int(metadata["candidate_count"])] += 1
        acc.existing_counts[int(metadata["existing_count"])] += 1
        shadow_key = str(metadata["shadow_key"])
        acc.valid_by_run[run_index].append(shadow_key)
        acc.outputs_by_shadow_key.setdefault(shadow_key, set()).add(
            str(metadata["normalized_output_sha256"])
        )


def _collect_capture_evidence(
    run_dirs: list[Path],
    audits_by_path: Mapping[Path, list[AuditAttempt]],
) -> _CaptureAccumulator:
    acc = _CaptureAccumulator(run_count=len(run_dirs))
    for run_index, run_dir in enumerate(run_dirs):
        capture_paths = sorted(
            run_dir.glob("samples/s*/attempt*/diagnostics/model_io_capture.jsonl")
        )
        acc.files += len(capture_paths)
        for capture_path in capture_paths:
            audit_path = capture_path.parent.parent / "api_audit.jsonl"
            audit_rows = audits_by_path.get(audit_path, [])
            _process_capture_file(acc, run_index, run_dir.name, capture_path, audit_rows)
    return acc


def _build_shadow_summary(acc: _CaptureAccumulator) -> dict[str, Any]:
    conflicting_key_count = sum(
        1 for outputs in acc.outputs_by_shadow_key.values() if len(outputs) > 1
    )
    shadow = _reuse_stats(acc.valid_by_run)
    shadow["by_stage"] = {}
    for stage in sorted(DEDUP_STAGES, key=lambda item: item.value):
        prefix = f"{stage.value}:"
        stage_keys = [[key for key in keys if key.startswith(prefix)] for keys in acc.valid_by_run]
        shadow["by_stage"][stage.value] = _reuse_stats(stage_keys)
    shadow["conflicting_key_count"] = conflicting_key_count
    return shadow


def _decide_feasibility(
    captures: Mapping[str, Any],
    shadow: Mapping[str, Any],
) -> tuple[str, list[str]]:
    invalid_evidence = int(captures["malformed_rows"]) + int(captures["invalid_rows"])
    if not captures["rows"] and not captures["malformed_rows"]:
        return "blocked_pending_capture", ["no_complete_capture"]
    if int(captures["runs_with_any_capture"]) < _MIN_RUNS_WITH_CAPTURE:
        return "blocked_pending_capture", ["insufficient_cross_run_capture"]
    if invalid_evidence:
        return "no_go", ["capture_validation_failed"]
    if int(captures["runs_with_valid_capture"]) < _MIN_RUNS_WITH_CAPTURE:
        return "no_go", ["insufficient_valid_run_capture"]
    if int(shadow["conflicting_key_count"]):
        return "no_go", ["shadow_key_output_conflict"]
    ratio = shadow["cross_run_savings_ratio"]
    if ratio is not None and ratio >= _DECISION_THRESHOLD:
        return "proceed_to_shadow", ["shadow_gain_above_threshold"]
    return "no_go", ["shadow_gain_below_threshold"]


def analyze_dedup_feasibility(results_root: str | Path) -> dict[str, Any]:
    """Analyze dedup audit and IO-capture logs to evaluate shadow-cache feasibility."""
    run_dirs = _run_directories(Path(results_root))
    run_ids = [path.name for path in run_dirs]
    raw, audits_by_path = _summarize_raw_audits(run_dirs)
    acc = _collect_capture_evidence(run_dirs, audits_by_path)
    shadow = _build_shadow_summary(acc)
    captures = acc.to_summary()
    decision, reasons = _decide_feasibility(captures, shadow)

    for index, run_dir in enumerate(run_dirs):
        stats = raw["runs"][index]
        stats["run_id"] = run_dir.name
        stats["capture_shadow_attempts"] = len(acc.valid_by_run[index])

    return {
        "schema_version": 1,
        "report_kind": "dedup_cache_feasibility",
        "generated_at": datetime.now(UTC).isoformat(),
        "input": str(Path(results_root).expanduser().resolve()),
        "run_ids": run_ids,
        "threshold": {
            "cross_run_savings_ratio": _DECISION_THRESHOLD,
            "minimum_runs_with_capture": _MIN_RUNS_WITH_CAPTURE,
        },
        "decision": decision,
        "reasons": reasons,
        "raw": raw,
        "captures": captures,
        "shadow": shadow,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser for writing a read-only dedup cache feasibility report."""
    parser = argparse.ArgumentParser(description="Analyze dedup audit and diagnostic captures")
    parser.add_argument(
        "input",
        help="LongMemEval results root or one run directory",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="explicit JSON report path",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint writing the dedup cache feasibility JSON report atomically."""
    args = build_parser().parse_args(argv)
    try:
        report = analyze_dedup_feasibility(args.input)
        atomic_write_json(
            Path(args.output).expanduser().resolve(),
            report,
            indent=2,
            sort_keys=True,
        )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


__all__ = [
    "analyze_dedup_feasibility",
    "build_parser",
    "main",
    "normalize_dedup_request",
]

if __name__ == "__main__":
    raise SystemExit(main())
