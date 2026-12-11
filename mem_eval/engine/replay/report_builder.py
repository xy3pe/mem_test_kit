"""Load, validate, aggregate, and export completed QA cutoff replay artifacts."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from typing import Any

from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.replay.report_render import (
    CSV_FIELDS,
    build_run_meta,
    write_replay_export_artifacts,
)

QA_REPLAY_EXPORT_SCHEMA_VERSION = 1
QA_REPLAY_EXPORT_REPORT_KIND = "qa_replay_export"

_REQUIRED_EVALUATION_FIELDS: tuple[str, ...] = (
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
)


class QAReplayReportError(RuntimeError):
    """A completed replay cannot be exported without ambiguity."""


@dataclass(frozen=True)
class QAReplayExportResult:
    """Paths and row count emitted by ``export_qa_replay_report``."""

    output_root: str
    row_count: int
    artifacts: Mapping[str, str]


@dataclass(frozen=True)
class QAReplayReportBundle:
    """In-memory validated replay report, derived rows, raw payloads, and metadata."""

    replay_root: Path
    manifest: Mapping[str, Any]
    summary: Mapping[str, Any]
    cutoffs: tuple[int, ...]
    rows: tuple[Mapping[str, Any], ...]
    payloads: tuple[Mapping[str, Any], ...]
    model_roles: tuple[Mapping[str, Any], ...]
    report: Mapping[str, Any]
    created_at: str


def _read_json(path: Path) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QAReplayReportError(f"cannot read JSON artifact: {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise QAReplayReportError(f"expected JSON object: {path}")
    return payload


def _positive_int(value: Any, name: str) -> int:
    if not isinstance(value, bool):
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise QAReplayReportError(f"{name} must be a positive integer") from exc
        if parsed > 0:
            return parsed
    raise QAReplayReportError(f"{name} must be a positive integer")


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
    seen: dict[str, None] = {}
    for row in rows:
        for value in row:
            session_id = str(value)
            if session_id:
                seen[session_id] = None
    return tuple(seen)


def validate_replay_payload(payload: Mapping[str, Any], *, cutoff: int, path: Path) -> None:
    """Validate one canonical v2 QA replay query result payload against ``cutoff``."""
    if payload.get("schema_version") != 2:
        raise QAReplayReportError(f"replay result schema is not v2: {path}")
    evaluation = _mapping(payload.get("evaluation"), f"evaluation object: {path}")
    if _positive_int(evaluation.get("top_k"), f"top_k: {path}") != cutoff:
        raise QAReplayReportError(f"replay result cutoff mismatch: {path}")
    replay = _mapping(payload.get("replay"), f"replay object: {path}")
    if _positive_int(replay.get("top_k"), f"replay top_k: {path}") != cutoff:
        raise QAReplayReportError(f"replay metadata cutoff mismatch: {path}")
    sections = (
        ("answer", "answer object"),
        ("judge", "judge object"),
        ("protocol_binding", "protocol binding"),
    )
    for key, label in sections:
        _mapping(payload.get(key), f"{label}: {path}")
    for name in _REQUIRED_EVALUATION_FIELDS:
        if not str(evaluation.get(name, "")).strip():
            raise QAReplayReportError(f"evaluation lacks {name}: {path}")
    if "judge_outputs" not in payload:
        raise QAReplayReportError(f"replay result lacks judge_outputs: {path}")


def derive_query_row(
    payload: Mapping[str, Any],
    *,
    run_id: str,
    model: str,
    thinking_enabled: str,
) -> Mapping[str, Any]:
    """Extract one flat CSV/aggregation row from a validated replay payload."""
    ev = _mapping(payload["evaluation"], "evaluation")
    answer = _mapping(payload["answer"], "answer")
    answer_meta = _mapping(answer.get("metadata", {}), "answer metadata")
    top_k = int(ev["top_k"])
    raw_ranked = _sequence(ev.get("ranked_event_ids", ()), "ranked_event_ids")[:top_k]
    raw_rel = _sequence(ev.get("relevant_event_ids", ()), "relevant_event_ids")
    relevant_events = frozenset(str(value) for value in raw_rel)
    event_hits = sum(1 for value in raw_ranked if str(value) in relevant_events)
    raw_gold = _sequence(ev.get("gold_session_ids", ()), "gold_session_ids")
    gold_sessions = frozenset(str(value) for value in raw_gold)
    raw_ret = _sequence(ev.get("returned_session_ids", ()), "returned_session_ids")[:top_k]
    session_hits = len(gold_sessions.intersection(_ordered_sessions(raw_ret)))
    metrics = _mapping(ev.get("metrics", {}), "evaluation metrics")
    row: dict[str, Any] = {name: str(ev[name]) for name in _REQUIRED_EVALUATION_FIELDS}
    for key in ("primary_metric_value", "judge_score", "judge_passed", "latency_ms"):
        row[key] = ev.get(key)
    for key in ("upstream_requests", "prompt_tokens", "completion_tokens"):
        row[key] = int(ev.get(key, 0))
    for key in ("answer_latency_ms", "judge_latency_ms"):
        row[key] = metrics.get(key)
    row["source_memory_retrieval_e2e_wall_ms"] = metrics.get("source_memory_retrieval_e2e_wall_ms")
    row["source_storage_recall_wall_ms"] = metrics.get("source_storage_recall_wall_ms")
    row.update(
        run_id=run_id,
        model=model,
        thinking_enabled=thinking_enabled,
        top_k=top_k,
        answer=str(answer.get("answer", "")),
        invalid_answer=bool(answer_meta.get("invalid_answer", False)),
        event_recall_at_k=(event_hits / len(relevant_events) if relevant_events else None),
        event_hit_count=event_hits,
        relevant_event_count=len(relevant_events),
        session_recall_at_k=(session_hits / len(gold_sessions) if gold_sessions else None),
        session_hit_count=session_hits,
        gold_session_count=len(gold_sessions),
        judge_output_count=len(payload.get("judge_outputs", ())),
    )
    return row


def _load_cutoff_entries(
    replay_root: Path,
    cutoff: int,
    cutoff_summary: Mapping[str, Any],
    context: Mapping[str, str],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    result_dir = replay_root / f"top{cutoff}" / "artifacts/canonical/query-results"
    if not result_dir.is_dir():
        raise QAReplayReportError(f"cutoff result directory is missing: {result_dir}")
    expected = _positive_int(
        cutoff_summary.get("query_count"), f"summary cutoff {cutoff} query_count"
    )
    paths = tuple(sorted(result_dir.glob("*.json")))
    if len(paths) != expected:
        msg = f"cutoff {cutoff} result count differs from summary: "
        raise QAReplayReportError(f"{msg}files={len(paths)} summary={expected}")
    rows: list[Mapping[str, Any]] = []
    payloads: list[Mapping[str, Any]] = []
    query_ids: set[str] = set()
    for path in paths:
        payload = _read_json(path)
        validate_replay_payload(payload, cutoff=cutoff, path=path)
        query_id = str(_mapping(payload["evaluation"], "evaluation")["query_id"])
        if query_id in query_ids:
            raise QAReplayReportError(f"cutoff {cutoff} query result is duplicated: {query_id}")
        query_ids.add(query_id)
        payloads.append(payload)
        rows.append(derive_query_row(payload, **context))
    return rows, payloads


_Rows = tuple[Mapping[str, Any], ...]


def load_replay_data(
    replay_root: Path,
) -> tuple[Mapping[str, Any], Mapping[str, Any], _Rows, _Rows, tuple[int, ...]]:
    """Load and validate replay manifest, summary, derived rows, raw payloads, and cutoffs."""
    manifest = _read_json(replay_root / "manifest.json")
    summary = _read_json(replay_root / "summary.json")
    if manifest.get("replay_kind") != "qa_cutoff":
        raise QAReplayReportError("manifest replay kind is not qa_cutoff")
    raw_cutoffs = _sequence(manifest.get("cutoffs"), "manifest cutoffs")
    cutoffs = tuple(sorted(_positive_int(value, "manifest cutoff") for value in raw_cutoffs))
    if not cutoffs:
        raise QAReplayReportError("manifest cutoffs cannot be empty")
    summary_cutoffs = _mapping(summary.get("cutoffs"), "summary cutoffs")
    if set(summary_cutoffs) != {str(value) for value in cutoffs}:
        raise QAReplayReportError("manifest and summary cutoffs differ")
    context = {
        "run_id": str(summary.get("source_run_id", replay_root.name)),
        "model": str(manifest.get("answer_judge_model", "")),
        "thinking_enabled": str(manifest.get("answer_judge_thinking_enabled", "")),
    }
    rows: list[Mapping[str, Any]] = []
    payloads: list[Mapping[str, Any]] = []
    for cutoff in cutoffs:
        cutoff_summary = _mapping(summary_cutoffs[str(cutoff)], f"summary cutoff {cutoff}")
        c_rows, c_payloads = _load_cutoff_entries(replay_root, cutoff, cutoff_summary, context)
        rows.extend(c_rows)
        payloads.extend(c_payloads)
    return manifest, summary, tuple(rows), tuple(payloads), cutoffs


def _aggregate_recall(
    rows: Sequence[Mapping[str, Any]],
    recall_field: str,
    hit_field: str,
    total_field: str,
    hit_out: str,
) -> Mapping[str, Any]:
    graded = [row for row in rows if row[total_field] > 0]
    hits = sum(int(row[hit_field]) for row in graded)
    total = sum(int(row[total_field]) for row in graded)
    return {
        "macro_recall": _mean([float(row[recall_field]) for row in graded]),
        "micro_recall": hits / total if total else None,
        "graded_query_count": len(graded),
        hit_out: hits,
        total_field: total,
    }


def compute_recall_summary(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """Compute macro/micro event recall over rows with relevant events."""
    return _aggregate_recall(
        rows, "event_recall_at_k", "event_hit_count", "relevant_event_count", "hit_event_count"
    )


def compute_session_summary(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """Compute macro/micro session recall over rows with gold sessions."""
    return _aggregate_recall(
        rows, "session_recall_at_k", "session_hit_count", "gold_session_count", "hit_session_count"
    )


def compute_source_counts(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, int]:
    """Count distinct queries per dataset source."""
    by_source: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        by_source[str(row["source_id"])].add(str(row["query_id"]))
    return {source: len(query_ids) for source, query_ids in sorted(by_source.items())}


def _single_count(by_cutoff: Mapping[int, Sequence[float]], key: tuple[str, ...]) -> int:
    counts = {len(values) for values in by_cutoff.values()}
    if len(counts) != 1:
        raise QAReplayReportError(f"primary score group has different sample counts: {key!r}")
    return next(iter(counts))


def compute_primary_scores(
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> tuple[Mapping[str, Any], ...]:
    """Group succeeded primary metric scores by source/family/protocol across cutoffs."""
    key_fields = (
        "source_id",
        "canonical_family",
        "protocol_id",
        "raw_family",
        "primary_metric_name",
    )
    grouped: dict[tuple[str, ...], dict[int, list[float]]] = defaultdict(dict)
    for row in rows:
        if row["status"] != "succeeded" or row["primary_metric_value"] is None:
            continue
        key = tuple(str(row[field]) for field in key_fields)
        grouped[key].setdefault(int(row["top_k"]), []).append(float(row["primary_metric_value"]))
    return tuple(
        {
            "source_id": key[0],
            "canonical_family": key[1],
            "protocol_id": key[2],
            "raw_family": key[3],
            "metric_name": key[4],
            "query_count": _single_count(grouped[key], key),
            "scores_by_cutoff": {
                str(c): _mean(grouped[key][c]) for c in cutoffs if c in grouped[key]
            },
        }
        for key in sorted(grouped)
    )


def compute_operational_summary(
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> Mapping[str, Mapping[str, Any]]:
    """Aggregate status, cache, token, request, and latency counts per cutoff."""
    result: dict[str, Mapping[str, Any]] = {}
    int_fields = ("judge_output_count", "upstream_requests", "prompt_tokens", "completion_tokens")
    lat_fields = ("latency_ms", "answer_latency_ms", "judge_latency_ms")
    for cutoff in cutoffs:
        selected = [row for row in rows if int(row["top_k"]) == cutoff]
        formal = [row for row in selected if row["status"] == "succeeded"]
        status_cnt = Counter(str(row["status"]) for row in selected)
        cache_cnt = Counter(str(row["cache_status"]) for row in formal)
        entry: dict[str, Any] = {
            "query_count": len(selected),
            "status_counts": dict(sorted(status_cnt.items())),
            "cache_counts": dict(sorted(cache_cnt.items())),
            "invalid_answer_count": sum(bool(row["invalid_answer"]) for row in formal),
        }
        for key in int_fields:
            entry[key] = sum(int(row[key]) for row in formal)
        for key in lat_fields:
            entry[key] = _mean([float(row[key]) for row in formal if row[key] is not None])
        result[str(cutoff)] = entry
    return result


def _recall_by_cutoff(
    rows: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
    summary_fn: Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Any]],
) -> Mapping[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for cutoff in cutoffs:
        selected = [row for row in rows if int(row["top_k"]) == cutoff]
        sources = sorted({row["source_id"] for row in selected})
        by_source = {
            source: summary_fn([row for row in selected if row["source_id"] == source])
            for source in sources
        }
        result[str(cutoff)] = {"overall": summary_fn(selected), "by_source": by_source}
    return result


def load_model_roles(
    source_deployment: str | Path | None,
    manifest: Mapping[str, Any],
) -> tuple[Mapping[str, Any], ...]:
    """Merge source deployment chat model roles with replay answer/judge overrides."""
    if source_deployment is None:
        return ()
    identity = _read_json(Path(source_deployment).expanduser().resolve() / ".release/identity.json")
    method_manifest = _mapping(identity.get("method_manifest"), "method_manifest")
    chat_models = _mapping(method_manifest.get("chat_models"), "chat_models")
    replay_model = str(manifest.get("answer_judge_model", ""))
    thinking_flag = str(manifest.get("answer_judge_thinking_enabled", ""))
    replay_thinking = "enabled" if thinking_flag == "true" else "disabled"
    replay_reasoning = str(manifest.get("answer_judge_reasoning_effort", "")) or None
    roles: list[dict[str, Any]] = []
    for role in ("extract", "query_rewrite", "answer", "judge"):
        model = _mapping(chat_models.get(role), f"chat model {role}")
        params = _mapping(model.get("parameters"), f"chat model {role} parameters")
        is_replay = role in {"answer", "judge"}
        effort = replay_reasoning if is_replay else model.get("reasoning_effort")
        src = "replay_manifest" if is_replay else "source_deployment_identity"
        roles.append(
            {
                "role": role,
                "model": replay_model if is_replay else str(model.get("model", "")),
                "thinking": replay_thinking if is_replay else str(params.get("thinking", "")),
                "reasoning_effort": effort,
                "configuration_source": src,
            }
        )
    return tuple(roles)


def _require_completed_replay(replay_result: str | Path) -> Path:
    replay_root = Path(replay_result).expanduser().resolve()
    if not (replay_root / "REPLAY_COMPLETE").is_file():
        raise QAReplayReportError(f"replay is not complete: {replay_root / 'REPLAY_COMPLETE'}")
    return replay_root


def build_qa_replay_report(
    replay_result: str | Path,
    *,
    source_deployment: str | Path | None = None,
    created_at: str | None = None,
) -> QAReplayReportBundle:
    """Validate a completed replay directory and compute the full report bundle."""
    replay_root = _require_completed_replay(replay_result)
    manifest, summary, rows, payloads, cutoffs = load_replay_data(replay_root)
    model_roles = load_model_roles(source_deployment, manifest)
    timestamp = created_at if created_at is not None else datetime.now(UTC).isoformat()
    model_keys = (
        "answer_judge_model",
        "answer_judge_thinking_enabled",
        "answer_judge_reasoning_effort",
        "token_limit_enabled",
    )
    report: dict[str, Any] = {
        "schema_version": QA_REPLAY_EXPORT_SCHEMA_VERSION,
        "report_kind": QA_REPLAY_EXPORT_REPORT_KIND,
        "created_at": timestamp,
        "replay_root": str(replay_root),
        "replay_run_id": replay_root.name,
        "source_run_id": str(summary.get("source_run_id", "")),
        "model": {key: manifest.get(key) for key in model_keys},
        "cutoffs": list(cutoffs),
        "query_count": len({row["query_id"] for row in rows}),
        "result_count": len(rows),
        "source_query_counts": compute_source_counts(rows),
        "model_roles": list(model_roles),
        "primary_scores": list(compute_primary_scores(rows, cutoffs)),
        "event_recall_by_cutoff": _recall_by_cutoff(rows, cutoffs, compute_recall_summary),
        "session_recall_by_cutoff": _recall_by_cutoff(rows, cutoffs, compute_session_summary),
        "operational_by_cutoff": compute_operational_summary(rows, cutoffs),
    }
    report["report_content_sha256"] = canonical_sha256(report)
    return QAReplayReportBundle(
        replay_root, manifest, summary, cutoffs, rows, payloads, model_roles, report, timestamp
    )


def export_qa_replay_report(
    replay_result: str | Path,
    *,
    output_root: str | Path | None = None,
    source_deployment: str | Path | None = None,
) -> QAReplayExportResult:
    """Validate and export a completed QA cutoff replay to JSON, Markdown, CSV, and JSONL."""
    replay_root = _require_completed_replay(replay_result)
    output = Path(output_root).expanduser().resolve() if output_root else replay_root
    if (output / "EXPERIMENT_COMPLETE").is_file():
        raise QAReplayReportError(
            f"refusing to export into a formal/probe result directory: {output}"
        )
    output.mkdir(parents=True, exist_ok=True)
    bundle = build_qa_replay_report(replay_root, source_deployment=source_deployment)
    artifacts = write_replay_export_artifacts(output, bundle, source_deployment=source_deployment)
    return QAReplayExportResult(str(output), len(bundle.rows), artifacts)


generate_qa_replay_report = export_qa_replay_report

__all__ = [
    "CSV_FIELDS",
    "QA_REPLAY_EXPORT_REPORT_KIND",
    "QA_REPLAY_EXPORT_SCHEMA_VERSION",
    "QAReplayExportResult",
    "QAReplayReportBundle",
    "QAReplayReportError",
    "build_qa_replay_report",
    "build_run_meta",
    "compute_operational_summary",
    "compute_primary_scores",
    "compute_recall_summary",
    "compute_session_summary",
    "compute_source_counts",
    "derive_query_row",
    "export_qa_replay_report",
    "generate_qa_replay_report",
    "load_model_roles",
    "load_replay_data",
    "validate_replay_payload",
]
