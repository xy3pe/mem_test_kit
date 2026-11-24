"""Export a completed QA cutoff replay as stable reporting artifacts."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean
from typing import Any, Mapping, Sequence

from ..contracts.specs import canonical_sha256
from ..sut.observer import snapshot_value


QA_REPLAY_EXPORT_SCHEMA_VERSION = 1
QA_REPLAY_EXPORT_REPORT_KIND = "qa_replay_export"

CSV_FIELDS = (
    "run_id",
    "model",
    "thinking_enabled",
    "source_id",
    "query_id",
    "history_id",
    "canonical_family",
    "raw_family",
    "context_profile_id",
    "feature_arm",
    "top_k",
    "status",
    "protocol_id",
    "primary_metric_name",
    "primary_metric_value",
    "judge_score",
    "judge_passed",
    "answer",
    "invalid_answer",
    "event_recall_at_k",
    "event_hit_count",
    "relevant_event_count",
    "session_recall_at_k",
    "session_hit_count",
    "gold_session_count",
    "judge_output_count",
    "cache_status",
    "upstream_requests",
    "prompt_tokens",
    "completion_tokens",
    "latency_ms",
    "answer_latency_ms",
    "judge_latency_ms",
    "source_memory_retrieval_e2e_wall_ms",
    "source_storage_recall_wall_ms",
)


class QAReplayReportError(RuntimeError):
    """A completed replay cannot be exported without ambiguity."""


@dataclass(frozen=True)
class QAReplayExportResult:
    output_root: str
    row_count: int
    artifacts: Mapping[str, str]


def _read_json(path: Path) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QAReplayReportError(f"cannot read JSON artifact: {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise QAReplayReportError(f"expected JSON object: {path}")
    return payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise QAReplayReportError(f"{name} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise QAReplayReportError(f"{name} must be a positive integer") from exc
    if result <= 0:
        raise QAReplayReportError(f"{name} must be a positive integer")
    return result


def _mean(values: Sequence[float]) -> float | None:
    return fmean(float(value) for value in values) if values else None


def _mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise QAReplayReportError(f"{name} must be an object")
    return value


def _sequence(value: Any, name: str) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)):
        raise QAReplayReportError(f"{name} must be an array")
    return value


def _ordered_sessions(rows: Sequence[Sequence[Any]]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for value in row:
            session_id = str(value)
            if session_id and session_id not in seen:
                seen.add(session_id)
                result.append(session_id)
    return tuple(result)


def _validate_replay_payload(
    payload: Mapping[str, Any],
    *,
    cutoff: int,
    path: Path,
) -> None:
    if payload.get("schema_version") != 2:
        raise QAReplayReportError(f"replay result schema is not v2: {path}")
    evaluation = _mapping(payload.get("evaluation"), f"evaluation object: {path}")
    if _positive_int(evaluation.get("top_k"), f"top_k: {path}") != cutoff:
        raise QAReplayReportError(f"replay result cutoff mismatch: {path}")
    replay = _mapping(payload.get("replay"), f"replay object: {path}")
    if _positive_int(replay.get("top_k"), f"replay top_k: {path}") != cutoff:
        raise QAReplayReportError(f"replay metadata cutoff mismatch: {path}")
    _mapping(payload.get("answer"), f"answer object: {path}")
    _mapping(payload.get("judge"), f"judge object: {path}")
    _mapping(payload.get("protocol_binding"), f"protocol binding: {path}")
    for name in (
        "query_id",
        "source_id",
        "history_id",
        "canonical_family",
        "raw_family",
        "protocol_id",
        "context_profile_id",
        "feature_arm",
        "status",
        "cache_status",
        "primary_metric_name",
    ):
        if not str(evaluation.get(name, "")).strip():
            raise QAReplayReportError(f"evaluation lacks {name}: {path}")
    if "judge_outputs" not in payload:
        raise QAReplayReportError(f"replay result lacks judge_outputs: {path}")


def _derived_row(
    payload: Mapping[str, Any],
    *,
    run_id: str,
    model: str,
    thinking_enabled: str,
) -> Mapping[str, Any]:
    evaluation = _mapping(payload["evaluation"], "evaluation")
    answer = _mapping(payload["answer"], "answer")
    answer_metadata = _mapping(answer.get("metadata", {}), "answer metadata")
    top_k = int(evaluation["top_k"])
    ranked_events = tuple(
        str(value)
        for value in _sequence(evaluation.get("ranked_event_ids", ()), "ranked_event_ids")[
            :top_k
        ]
    )
    relevant_events = frozenset(
        str(value)
        for value in _sequence(
            evaluation.get("relevant_event_ids", ()), "relevant_event_ids"
        )
    )
    event_hits = sum(1 for event_id in ranked_events if event_id in relevant_events)
    gold_sessions = frozenset(
        str(value)
        for value in _sequence(
            evaluation.get("gold_session_ids", ()), "gold_session_ids"
        )
    )
    returned_sessions = frozenset(
        _ordered_sessions(
            _sequence(
                evaluation.get("returned_session_ids", ()), "returned_session_ids"
            )[:top_k]
        )
    )
    session_hits = len(gold_sessions.intersection(returned_sessions))
    metrics = _mapping(evaluation.get("metrics", {}), "evaluation metrics")
    return {
        "run_id": run_id,
        "model": model,
        "thinking_enabled": thinking_enabled,
        "source_id": str(evaluation["source_id"]),
        "query_id": str(evaluation["query_id"]),
        "history_id": str(evaluation["history_id"]),
        "canonical_family": str(evaluation["canonical_family"]),
        "raw_family": str(evaluation["raw_family"]),
        "context_profile_id": str(evaluation["context_profile_id"]),
        "feature_arm": str(evaluation["feature_arm"]),
        "top_k": top_k,
        "status": str(evaluation["status"]),
        "protocol_id": str(evaluation["protocol_id"]),
        "primary_metric_name": str(evaluation["primary_metric_name"]),
        "primary_metric_value": evaluation.get("primary_metric_value"),
        "judge_score": evaluation.get("judge_score"),
        "judge_passed": evaluation.get("judge_passed"),
        "answer": str(answer.get("answer", "")),
        "invalid_answer": bool(answer_metadata.get("invalid_answer", False)),
        "event_recall_at_k": (
            event_hits / len(relevant_events) if relevant_events else None
        ),
        "event_hit_count": event_hits,
        "relevant_event_count": len(relevant_events),
        "session_recall_at_k": (
            session_hits / len(gold_sessions) if gold_sessions else None
        ),
        "session_hit_count": session_hits,
        "gold_session_count": len(gold_sessions),
        "judge_output_count": len(payload.get("judge_outputs", ())),
        "cache_status": str(evaluation["cache_status"]),
        "upstream_requests": int(evaluation.get("upstream_requests", 0)),
        "prompt_tokens": int(evaluation.get("prompt_tokens", 0)),
        "completion_tokens": int(evaluation.get("completion_tokens", 0)),
        "latency_ms": evaluation.get("latency_ms"),
        "answer_latency_ms": metrics.get("answer_latency_ms"),
        "judge_latency_ms": metrics.get("judge_latency_ms"),
        "source_memory_retrieval_e2e_wall_ms": metrics.get(
            "source_memory_retrieval_e2e_wall_ms"
        ),
        "source_storage_recall_wall_ms": metrics.get("source_storage_recall_wall_ms"),
    }


def _load_rows(replay_root: Path) -> tuple[Mapping[str, Any], Mapping[str, Any], tuple[Mapping[str, Any], ...], tuple[int, ...]]:
    manifest_path = replay_root / "manifest.json"
    manifest = _read_json(manifest_path)
    summary = _read_json(replay_root / "summary.json")
    if manifest.get("replay_kind") != "qa_cutoff":
        raise QAReplayReportError("manifest replay kind is not qa_cutoff")
    cutoffs = tuple(
        sorted(
            _positive_int(value, "manifest cutoff")
            for value in _sequence(manifest.get("cutoffs"), "manifest cutoffs")
        )
    )
    if not cutoffs:
        raise QAReplayReportError("manifest cutoffs cannot be empty")
    summary_cutoffs = _mapping(summary.get("cutoffs"), "summary cutoffs")
    if set(summary_cutoffs) != {str(value) for value in cutoffs}:
        raise QAReplayReportError("manifest and summary cutoffs differ")

    run_id = str(summary.get("source_run_id", replay_root.name))
    model = str(manifest.get("answer_judge_model", ""))
    thinking_enabled = str(manifest.get("answer_judge_thinking_enabled", ""))
    rows: list[Mapping[str, Any]] = []
    for cutoff in cutoffs:
        result_dir = replay_root / f"top{cutoff}" / "artifacts/canonical/query-results"
        if not result_dir.is_dir():
            raise QAReplayReportError(f"cutoff result directory is missing: {result_dir}")
        cutoff_summary = _mapping(
            summary_cutoffs[str(cutoff)], f"summary cutoff {cutoff}"
        )
        expected_count = _positive_int(
            cutoff_summary.get("query_count"), f"summary cutoff {cutoff} query_count"
        )
        paths = tuple(sorted(result_dir.glob("*.json")))
        if len(paths) != expected_count:
            raise QAReplayReportError(
                f"cutoff {cutoff} result count differs from summary: "
                f"files={len(paths)} summary={expected_count}"
            )
        query_ids: set[str] = set()
        for path in paths:
            payload = _read_json(path)
            _validate_replay_payload(payload, cutoff=cutoff, path=path)
            evaluation = _mapping(payload["evaluation"], "evaluation")
            query_id = str(evaluation["query_id"])
            if query_id in query_ids:
                raise QAReplayReportError(
                    f"cutoff {cutoff} query result is duplicated: {query_id}"
                )
            query_ids.add(query_id)
            rows.append(
                _derived_row(
                    payload,
                    run_id=run_id,
                    model=model,
                    thinking_enabled=thinking_enabled,
                )
            )
    return manifest, summary, tuple(rows), cutoffs


def _recall_summary(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    graded = [row for row in rows if row["relevant_event_count"] > 0]
    macro = _mean([float(row["event_recall_at_k"]) for row in graded])
    hits = sum(int(row["event_hit_count"]) for row in graded)
    relevant = sum(int(row["relevant_event_count"]) for row in graded)
    return {
        "macro_recall": macro,
        "micro_recall": hits / relevant if relevant else None,
        "graded_query_count": len(graded),
        "hit_event_count": hits,
        "relevant_event_count": relevant,
    }


def _session_summary(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    graded = [row for row in rows if row["gold_session_count"] > 0]
    macro = _mean([float(row["session_recall_at_k"]) for row in graded])
    hits = sum(int(row["session_hit_count"]) for row in graded)
    gold = sum(int(row["gold_session_count"]) for row in graded)
    return {
        "macro_recall": macro,
        "micro_recall": hits / gold if gold else None,
        "graded_query_count": len(graded),
        "hit_session_count": hits,
        "gold_session_count": gold,
    }


def _source_counts(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, int]:
    by_source: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        by_source[str(row["source_id"])].add(str(row["query_id"]))
    return {source: len(query_ids) for source, query_ids in sorted(by_source.items())}


def _primary_scores(
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> tuple[Mapping[str, Any], ...]:
    grouped: dict[tuple[str, str, str, str, str], dict[int, list[float]]] = defaultdict(
        dict
    )
    for row in rows:
        if row["status"] != "succeeded" or row["primary_metric_value"] is None:
            continue
        key = (
            str(row["source_id"]),
            str(row["canonical_family"]),
            str(row["protocol_id"]),
            str(row["raw_family"]),
            str(row["primary_metric_name"]),
        )
        grouped[key].setdefault(int(row["top_k"]), []).append(
            float(row["primary_metric_value"])
        )
    result = []
    for key in sorted(grouped):
        by_cutoff = grouped[key]
        counts = {len(values) for values in by_cutoff.values()}
        if len(counts) != 1:
            raise QAReplayReportError(
                f"primary score group has different sample counts: {key!r}"
            )
        result.append(
            {
                "source_id": key[0],
                "canonical_family": key[1],
                "protocol_id": key[2],
                "raw_family": key[3],
                "metric_name": key[4],
                "query_count": next(iter(counts)),
                "scores_by_cutoff": {
                    str(cutoff): _mean(by_cutoff[cutoff])
                    for cutoff in cutoffs
                    if cutoff in by_cutoff
                },
            }
        )
    return tuple(result)


def _operational_summary(
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> Mapping[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for cutoff in cutoffs:
        selected = [row for row in rows if int(row["top_k"]) == cutoff]
        formal = [row for row in selected if row["status"] == "succeeded"]
        result[str(cutoff)] = {
            "query_count": len(selected),
            "status_counts": dict(
                sorted(Counter(str(row["status"]) for row in selected).items())
            ),
            "cache_counts": dict(
                sorted(Counter(str(row["cache_status"]) for row in formal).items())
            ),
            "invalid_answer_count": sum(bool(row["invalid_answer"]) for row in formal),
            "judge_output_count": sum(
                int(row["judge_output_count"]) for row in formal
            ),
            "upstream_requests": sum(
                int(row["upstream_requests"]) for row in formal
            ),
            "prompt_tokens": sum(int(row["prompt_tokens"]) for row in formal),
            "completion_tokens": sum(
                int(row["completion_tokens"]) for row in formal
            ),
            "latency_ms": _mean(
                [float(row["latency_ms"]) for row in formal if row["latency_ms"] is not None]
            ),
            "answer_latency_ms": _mean(
                [
                    float(row["answer_latency_ms"])
                    for row in formal
                    if row["answer_latency_ms"] is not None
                ]
            ),
            "judge_latency_ms": _mean(
                [
                    float(row["judge_latency_ms"])
                    for row in formal
                    if row["judge_latency_ms"] is not None
                ]
            ),
        }
    return result


def _event_recall_by_cutoff(
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> Mapping[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for cutoff in cutoffs:
        selected = [row for row in rows if int(row["top_k"]) == cutoff]
        by_source = {
            source: _recall_summary(
                [row for row in selected if row["source_id"] == source]
            )
            for source in sorted({row["source_id"] for row in selected})
        }
        result[str(cutoff)] = {
            "overall": _recall_summary(selected),
            "by_source": by_source,
        }
    return result


def _session_recall_by_cutoff(
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> Mapping[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for cutoff in cutoffs:
        selected = [row for row in rows if int(row["top_k"]) == cutoff]
        by_source = {
            source: _session_summary(
                [row for row in selected if row["source_id"] == source]
            )
            for source in sorted({row["source_id"] for row in selected})
        }
        result[str(cutoff)] = {
            "overall": _session_summary(selected),
            "by_source": by_source,
        }
    return result


def _build_report(
    *,
    replay_root: Path,
    manifest: Mapping[str, Any],
    summary: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
    created_at: str,
    model_roles: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any]:
    report: dict[str, Any] = {
        "schema_version": QA_REPLAY_EXPORT_SCHEMA_VERSION,
        "report_kind": QA_REPLAY_EXPORT_REPORT_KIND,
        "created_at": created_at,
        "replay_root": str(replay_root),
        "replay_run_id": replay_root.name,
        "source_run_id": str(summary.get("source_run_id", "")),
        "model": {
            "answer_judge_model": manifest.get("answer_judge_model"),
            "answer_judge_thinking_enabled": manifest.get(
                "answer_judge_thinking_enabled"
            ),
            "answer_judge_reasoning_effort": manifest.get(
                "answer_judge_reasoning_effort"
            ),
            "token_limit_enabled": manifest.get("token_limit_enabled"),
        },
        "cutoffs": list(cutoffs),
        "query_count": len({row["query_id"] for row in rows}),
        "result_count": len(rows),
        "source_query_counts": _source_counts(rows),
        "model_roles": list(model_roles),
        "primary_scores": list(_primary_scores(rows, cutoffs)),
        "event_recall_by_cutoff": _event_recall_by_cutoff(rows, cutoffs),
        "session_recall_by_cutoff": _session_recall_by_cutoff(rows, cutoffs),
        "operational_by_cutoff": _operational_summary(rows, cutoffs),
    }
    report["report_content_sha256"] = canonical_sha256(report)
    return report


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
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


def _write_csv_atomic(path: Path, rows: Sequence[Mapping[str, Any]]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({field: row.get(field, "") for field in CSV_FIELDS})
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return _sha256_file(path)


def _write_details_atomic(
    path: Path,
    payloads: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    *,
    run_id: str,
    model: str,
    thinking_enabled: str,
) -> str:
    if len(payloads) != len(rows):
        raise QAReplayReportError("payload and derived row counts differ")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            for payload, row in zip(payloads, rows, strict=True):
                detail = {
                    **payload,
                    "export": {
                        "run_id": run_id,
                        "model": model,
                        "thinking_enabled": thinking_enabled,
                        "event_recall_at_k": row["event_recall_at_k"],
                        "session_recall_at_k": row["session_recall_at_k"],
                    },
                }
                handle.write(
                    json.dumps(
                        snapshot_value(detail),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return _sha256_file(path)


def _markdown_cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value).replace("|", "\\|")


def _render_markdown(
    report: Mapping[str, Any],
    cutoffs: Sequence[int],
) -> str:
    cutoff_header = "".join(f" top{cutoff} |" for cutoff in cutoffs)
    lines = [
        "# QA Replay Report",
        "",
        f"- Replay run: `{report['replay_run_id']}`",
        f"- Source run: `{report['source_run_id']}`",
        f"- Model: `{report['model']['answer_judge_model']}`",
        f"- Thinking enabled: `{report['model']['answer_judge_thinking_enabled']}`",
        f"- Queries: {report['query_count']}",
        f"- Results: {report['result_count']}",
    ]
    if report.get("model_roles"):
        lines.extend(
            [
                "",
                "## Model Roles",
                "",
                "| Role | Model | Thinking | Reasoning effort | Config source |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for role in report["model_roles"]:
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(role.get(name))
                    for name in (
                        "role",
                        "model",
                        "thinking",
                        "reasoning_effort",
                        "configuration_source",
                    )
                )
                + " |"
            )
    lines.extend(
        [
            "",
            "## Primary Scores",
            "",
            "| Source | Family | Raw family | Metric | N |" + cutoff_header,
            "| --- | --- | --- | --- | --- |" + " --- |" * len(cutoffs),
        ]
    )
    for score in report["primary_scores"]:
        cells = [
            score["source_id"],
            score["canonical_family"],
            score["raw_family"],
            score["metric_name"],
            score["query_count"],
        ]
        cells.extend(
            score["scores_by_cutoff"].get(str(cutoff)) for cutoff in cutoffs
        )
        lines.append(
            "| " + " | ".join(_markdown_cell(value) for value in cells) + " |"
        )
    lines.extend(
        [
            "",
            "## Event Recall",
            "",
            "| Scope | Top K | Macro | Micro | Graded queries | Hit events | Relevant events |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for cutoff in cutoffs:
        recall = report["event_recall_by_cutoff"][str(cutoff)]
        for scope, values in (
            ("overall", recall["overall"]),
            *(
                (f"source:{source}", values)
                for source, values in recall["by_source"].items()
            ),
        ):
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(value)
                    for value in (
                        scope,
                        cutoff,
                        values["macro_recall"],
                        values["micro_recall"],
                        values["graded_query_count"],
                        values["hit_event_count"],
                        values["relevant_event_count"],
                    )
                )
                + " |"
            )
    lines.extend(
        [
            "",
            "## Session Recall",
            "",
            "| Scope | Top K | Macro | Micro | Graded queries | Hit sessions | Gold sessions |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for cutoff in cutoffs:
        recall = report["session_recall_by_cutoff"][str(cutoff)]
        for scope, values in (
            ("overall", recall["overall"]),
            *(
                (f"source:{source}", values)
                for source, values in recall["by_source"].items()
            ),
        ):
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(value)
                    for value in (
                        scope,
                        cutoff,
                        values["macro_recall"],
                        values["micro_recall"],
                        values["graded_query_count"],
                        values["hit_session_count"],
                        values["gold_session_count"],
                    )
                )
                + " |"
            )
    lines.extend(
        [
            "",
            "## Operational Summary",
            "",
            "| Top K | Queries | Status | Invalid answers | Judge outputs | Upstream requests | Prompt tokens | Completion tokens |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for cutoff in cutoffs:
        values = report["operational_by_cutoff"][str(cutoff)]
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(value)
                for value in (
                    cutoff,
                    values["query_count"],
                    json.dumps(values["status_counts"], sort_keys=True),
                    values["invalid_answer_count"],
                    values["judge_output_count"],
                    values["upstream_requests"],
                    values["prompt_tokens"],
                    values["completion_tokens"],
                )
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Artifacts",
            "",
            "- `report.json`: machine-readable report",
            "- `query_results.csv`: one row per query and topK",
            "- `query_details.jsonl`: complete answer raw output, judge outputs, and protocol artifacts",
            "- `run_meta.json`: run identity, output hashes, and export metadata",
            "",
        ]
    )
    return "\n".join(lines) + "\n"


def _artifact_record(path: Path, sha256: str) -> Mapping[str, Any]:
    return {
        "path": path.name,
        "sha256": sha256,
        "size_bytes": path.stat().st_size,
    }


def _model_roles_from_source_deployment(
    source_deployment: str | Path | None,
    manifest: Mapping[str, Any],
) -> tuple[Mapping[str, Any], ...]:
    if source_deployment is None:
        return ()
    identity_path = (
        Path(source_deployment).expanduser().resolve() / ".release/identity.json"
    )
    identity = _read_json(identity_path)
    method_manifest = _mapping(identity.get("method_manifest"), "method_manifest")
    chat_models = _mapping(method_manifest.get("chat_models"), "chat_models")
    roles: list[Mapping[str, Any]] = []
    for role in ("extract", "query_rewrite", "answer", "judge"):
        model = _mapping(chat_models.get(role), f"chat model {role}")
        parameters = _mapping(model.get("parameters"), f"chat model {role} parameters")
        roles.append(
            {
                "role": role,
                "model": str(model.get("model", "")),
                "thinking": str(parameters.get("thinking", "")),
                "reasoning_effort": model.get("reasoning_effort"),
                "configuration_source": "source_deployment_identity",
            }
        )
    replay_model = str(manifest.get("answer_judge_model", ""))
    replay_thinking = str(manifest.get("answer_judge_thinking_enabled", ""))
    replay_reasoning = str(manifest.get("answer_judge_reasoning_effort", ""))
    for role in roles:
        if role["role"] in {"answer", "judge"}:
            role["model"] = replay_model
            role["thinking"] = "enabled" if replay_thinking == "true" else "disabled"
            role["reasoning_effort"] = replay_reasoning or None
            role["configuration_source"] = "replay_manifest"
    return tuple(roles)


def generate_qa_replay_report(
    replay_result: str | Path,
    *,
    output_root: str | Path | None = None,
    source_deployment: str | Path | None = None,
) -> QAReplayExportResult:
    replay_root = Path(replay_result).expanduser().resolve()
    if not (replay_root / "REPLAY_COMPLETE").is_file():
        raise QAReplayReportError(
            f"replay is not complete: {replay_root / 'REPLAY_COMPLETE'}"
        )
    output = Path(output_root).expanduser().resolve() if output_root else replay_root
    if (output / "EXPERIMENT_COMPLETE").is_file():
        raise QAReplayReportError(
            f"refusing to export into a formal/probe result directory: {output}"
        )
    output.mkdir(parents=True, exist_ok=True)

    manifest, summary, rows, cutoffs = _load_rows(replay_root)
    model_roles = _model_roles_from_source_deployment(source_deployment, manifest)
    payloads: list[Mapping[str, Any]] = []
    for cutoff in cutoffs:
        for path in sorted(
            (replay_root / f"top{cutoff}" / "artifacts/canonical/query-results").glob(
                "*.json"
            )
        ):
            payloads.append(_read_json(path))

    created_at = datetime.now(timezone.utc).isoformat()
    report = _build_report(
        replay_root=replay_root,
        manifest=manifest,
        summary=summary,
        rows=rows,
        cutoffs=cutoffs,
        model_roles=model_roles,
        created_at=created_at,
    )
    report_path = output / "report.json"
    markdown_path = output / "report.md"
    csv_path = output / "query_results.csv"
    details_path = output / "query_details.jsonl"
    run_meta_path = output / "run_meta.json"

    report_json = (
        json.dumps(snapshot_value(report), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n"
    ).encode("utf-8")
    report_markdown = _render_markdown(report, cutoffs).encode("utf-8")
    _atomic_write_bytes(report_path, report_json)
    _atomic_write_bytes(markdown_path, report_markdown)
    csv_sha256 = _write_csv_atomic(csv_path, rows)
    details_sha256 = _write_details_atomic(
        details_path,
        payloads,
        rows,
        run_id=str(summary.get("source_run_id", replay_root.name)),
        model=str(manifest.get("answer_judge_model", "")),
        thinking_enabled=str(manifest.get("answer_judge_thinking_enabled", "")),
    )

    task_errors = replay_root / "task-errors.jsonl"
    archived_task_errors = replay_root / "task-errors.pre_resume.jsonl"
    run_meta = {
        "schema_version": QA_REPLAY_EXPORT_SCHEMA_VERSION,
        "report_kind": QA_REPLAY_EXPORT_REPORT_KIND,
        "created_at": created_at,
        "replay_result": str(replay_root),
        "replay_run_id": replay_root.name,
        "source_run_id": str(summary.get("source_run_id", "")),
        "source_result": manifest.get("source_result"),
        "source_migration_manifest_sha256": manifest.get(
            "source_migration_manifest_sha256"
        ),
        "model": report["model"],
        "model_roles": report["model_roles"],
        "source_deployment": (
            str(Path(source_deployment).expanduser().resolve())
            if source_deployment is not None
            else None
        ),
        "source_deployment_identity_sha256": (
            _sha256_file(
                Path(source_deployment).expanduser().resolve()
                / ".release/identity.json"
            )
            if source_deployment is not None
            else None
        ),
        "cutoffs": list(cutoffs),
        "query_count": len({row["query_id"] for row in rows}),
        "result_count": len(rows),
        "source_query_counts": _source_counts(rows),
        "active_task_error_count": (
            sum(1 for _ in task_errors.open(encoding="utf-8"))
            if task_errors.is_file()
            else 0
        ),
        "archived_task_error_count": (
            sum(1 for _ in archived_task_errors.open(encoding="utf-8"))
            if archived_task_errors.is_file()
            else 0
        ),
        "artifacts": {
            "report_json": _artifact_record(report_path, _sha256_file(report_path)),
            "report_markdown": _artifact_record(
                markdown_path, _sha256_file(markdown_path)
            ),
            "query_results_csv": _artifact_record(csv_path, csv_sha256),
            "query_details_jsonl": _artifact_record(details_path, details_sha256),
        },
    }
    _atomic_write_bytes(
        run_meta_path,
        (
            json.dumps(snapshot_value(run_meta), ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        ).encode("utf-8"),
    )
    return QAReplayExportResult(
        output_root=str(output),
        row_count=len(rows),
        artifacts={
            "report_json": str(report_path),
            "report_markdown": str(markdown_path),
            "query_results_csv": str(csv_path),
            "query_details_jsonl": str(details_path),
            "run_meta_json": str(run_meta_path),
        },
    )


__all__ = [
    "CSV_FIELDS",
    "QAReplayExportResult",
    "QAReplayReportError",
    "generate_qa_replay_report",
]
