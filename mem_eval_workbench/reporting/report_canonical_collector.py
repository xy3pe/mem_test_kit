"""Canonical worker job discovery, telemetry adaptation, and context loading."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.metrics.failure_diagnosis import (
    ContextNormalizeOptions,
    extract_history_build_index,
    normalize_agent_memory_contexts,
)
from mem_eval_workbench.reporting.formatters import as_dict, redact_public_text
from mem_eval_workbench.reporting.report_io import iter_jsonl, safe_read_json
from mem_eval_workbench.reporting.report_models import STAGE_TO_PHASE, TelemetryEvent


@dataclass
class JobContext:
    """Context identifiers for one canonical worker job."""

    kind: str
    src: str
    hid: str
    qid: str | None
    cutoffs: tuple[int, ...]


def resolve_event_phase(kind: str, stage: str, fallback: Any = None) -> str:
    """Resolve coarse reporting phase from job kind and model call stage."""
    if kind == "history_build":
        return "history_build"
    if stage == "embedding":
        return "retrieval"
    if stage in ("answer", "judge"):
        return stage
    return str(fallback or STAGE_TO_PHASE.get(stage, "retrieval"))


def contexts_from_retrieval_record(
    retrieval: Mapping[str, Any],
    base: Path,
    units_by_id: Mapping[str, Mapping[str, Any]] | None,
    top_k: int,
) -> tuple[dict[str, Any], ...]:
    """Normalize retrieved contexts from an evaluation cutoff record or snapshot artifact."""
    source: Mapping[str, Any] = retrieval
    ranked_items = source.get("ranked_items")
    contents = source.get("contents")
    has_ranked = isinstance(ranked_items, list) and bool(ranked_items)
    has_contents = isinstance(contents, list) and bool(contents)
    if not has_ranked and not has_contents:
        artifact_rel = source.get("artifact_path")
        if isinstance(artifact_rel, str) and artifact_rel.strip():
            snap_doc = safe_read_json(base / "artifacts" / artifact_rel)
            if isinstance(snap_doc, Mapping):
                source = snap_doc
                ranked_items = source.get("ranked_items")
                contents = source.get("contents")

    opts = ContextNormalizeOptions(
        events_by_item=source.get("events_by_item") or (),
        sessions_by_item=source.get("context_session_ids") or (),
        units_by_id=units_by_id,
        top_k=top_k,
        sanitize=redact_public_text,
        keep_full_content=True,
    )
    if isinstance(ranked_items, list) and ranked_items:
        dict_items = [item for item in ranked_items if isinstance(item, Mapping)]
        if dict_items:
            return normalize_agent_memory_contexts(dict_items, opts)
    if isinstance(contents, list) and contents:
        ranked_ids = source.get("ranked_unit_ids")
        id_list = ranked_ids if isinstance(ranked_ids, list) else []
        synth = [
            {"unit_id": str(id_list[i]) if i < len(id_list) else "", "content": str(text)}
            for i, text in enumerate(contents)
        ]
        return normalize_agent_memory_contexts(synth, opts)
    return ()


def _adapt_audit_row(row: Mapping[str, Any], stage: str, phase: str) -> dict[str, Any]:
    cache_status = str(row.get("cache_status") or "bypass").strip().lower()
    status_ok = str(row.get("status") or "").strip().lower() in {
        "success",
        "succeeded",
        "completed",
        "ok",
    }
    raw_http = row.get("http_status")
    http_status = (
        int(raw_http)
        if isinstance(raw_http, int) and not isinstance(raw_http, bool)
        else (200 if status_ok else 500)
    )
    usage = dict(row["usage"]) if isinstance(row.get("usage"), Mapping) else {}
    wall_ms = row.get("elapsed_ms")
    if not isinstance(wall_ms, (int, float)):
        wall_ms = row.get("wall_ms")

    count = max(1, int(row.get("input_count") or 1)) if stage == "embedding" else 1
    if cache_status == "hit":
        lookups, hits, misses, bypass, upstream = count, count, 0, 0, 0
        eff_usage: dict[str, Any] = {}
        cached_usage = usage
    elif cache_status == "miss":
        lookups, hits, misses, bypass, upstream = count, 0, count, 0, 1
        eff_usage, cached_usage = usage, {}
    else:
        lookups, hits, misses, bypass, upstream = 0, 0, 0, count, 1
        eff_usage, cached_usage = usage, {}

    adapted: dict[str, Any] = {
        "stage": stage,
        "phase": phase,
        "status": http_status,
        "lookups": lookups,
        "hits": hits,
        "misses": misses,
        "bypass": bypass,
        "upstream": upstream,
        "usage": eff_usage,
        "cached_usage": cached_usage,
    }
    if stage == "embedding":
        adapted["upstream_items"] = 0 if cache_status == "hit" else count
    if isinstance(wall_ms, (int, float)):
        adapted["wall_ms"] = float(wall_ms)
    return adapted


def telemetry_from_api_audit(audit_path: Path, ctx: JobContext) -> list[TelemetryEvent]:
    """Convert ``api_audit.jsonl`` model-call rows into normalized telemetry events."""
    events: list[TelemetryEvent] = []
    for row in iter_jsonl(audit_path):
        if row.get("event") != "model_call_attempt":
            continue
        stage = str(row.get("stage") or row.get("category") or "").strip()
        if not stage:
            continue
        phase = resolve_event_phase(ctx.kind, stage)
        adapted = _adapt_audit_row(row, stage, phase)
        top_k_val = row.get("top_k")
        if top_k_val is None and phase in ("answer", "judge") and len(ctx.cutoffs) == 1:
            top_k_val = ctx.cutoffs[0]
        row_qid = row.get("query_id") or ctx.qid
        events.append(
            TelemetryEvent(
                stage=stage,
                phase=phase,
                source_id=str(row.get("source_id") or ctx.src),
                history_id=str(row.get("history_id") or ctx.hid),
                query_id=str(row_qid) if row_qid else None,
                top_k=int(top_k_val) if top_k_val is not None else None,
                raw=adapted,
            )
        )
    return events


def telemetry_from_sut_observations(observations: Any, ctx: JobContext) -> list[TelemetryEvent]:
    """Convert SUT-reported ``observations`` into normalized telemetry events."""
    if not isinstance(observations, list):
        return []
    events: list[TelemetryEvent] = []
    for obs in observations:
        if not isinstance(obs, Mapping):
            continue
        usage_status = str(obs.get("usage_status") or "").strip().lower()
        usage = obs.get("usage")
        if usage_status == "not_applicable" or not isinstance(usage, Mapping) or not usage:
            continue
        work_kind = str(obs.get("work_kind") or "").strip().lower()
        if "embed" in work_kind:
            stage = "embedding"
        elif work_kind in STAGE_TO_PHASE:
            stage = work_kind
        else:
            stage = "extract" if ctx.kind == "history_build" else "query_rewrite"
        meta_cache = str(as_dict(obs.get("metadata")).get("cache_status") or "").strip().lower()
        is_hit = usage_status == "cache" or meta_cache == "hit"
        is_miss = (not is_hit) and meta_cache == "miss"
        state_ok = str(obs.get("state") or "succeeded").strip().lower() in {
            "success",
            "succeeded",
            "completed",
            "ok",
        }
        adapted: dict[str, Any] = {
            "stage": stage,
            "phase": ctx.kind,
            "status": 200 if state_ok else 500,
            "lookups": 1 if (is_hit or is_miss) else 0,
            "hits": 1 if is_hit else 0,
            "misses": 1 if is_miss else 0,
            "bypass": 0 if (is_hit or is_miss) else 1,
            "upstream": 0 if is_hit else 1,
            "usage": {} if is_hit else dict(usage),
            "cached_usage": dict(usage) if is_hit else {},
        }
        if stage == "embedding":
            adapted["upstream_items"] = 0 if is_hit else 1
        if isinstance(obs.get("duration_ms"), (int, float)):
            adapted["wall_ms"] = float(obs["duration_ms"])
        events.append(
            TelemetryEvent(
                stage=stage,
                phase=ctx.kind,
                source_id=ctx.src,
                history_id=ctx.hid,
                query_id=ctx.qid,
                top_k=None,
                raw=adapted,
            )
        )
    return events


def _inspect_worker_job_dir(job_dir: Path, kind: str) -> tuple[str, str | None, str]:
    hid, qid, status = "", None, "unknown"
    if kind == "history_build":
        am = safe_read_json(job_dir / "add_metrics.json")
        if isinstance(am, Mapping):
            hid = str(am.get("history_id") or "")
            st = str(am.get("status") or "").strip().lower()
            status = "succeeded" if st in {"completed", "succeeded"} else (st or "unknown")
        return hid, qid, status
    for fname in ("query_execution.json", "outcome.json"):
        doc = safe_read_json(job_dir / fname)
        if isinstance(doc, Mapping):
            hid = hid or str(doc.get("history_id") or "")
            if qid is None and doc.get("query_id"):
                qid = str(doc["query_id"])
            if status == "unknown" and doc.get("status"):
                status = str(doc["status"])
    if not hid or qid is None:
        for row in iter_jsonl(job_dir / "api_audit.jsonl"):
            hid = hid or str(row.get("history_id") or "")
            if qid is None and row.get("query_id"):
                qid = str(row["query_id"])
            if hid and qid is not None:
                break
    return hid, qid, status


def _discover_worker_job_rows(
    run: Path,
) -> list[tuple[str, str, str, str | None, str, str | None]]:
    rows: list[tuple[str, str, str, str | None, str, str | None]] = []
    cw_root = run / "canonical-worker"
    if not cw_root.is_dir():
        return rows
    for kind in ("history_build", "query_eval"):
        kind_dir = cw_root / kind
        if not kind_dir.is_dir():
            continue
        for job_dir in sorted(p for p in kind_dir.iterdir() if p.is_dir()):
            hid, qid, status = _inspect_worker_job_dir(job_dir, kind)
            rows.append((job_dir.name, kind, hid, qid, status, None))
    return rows


def load_job_rows(run: Path) -> list[tuple[str, str, str, str | None, str, str | None]]:
    """Load canonical worker job rows from SQLite RunStore, job JSONs, or worker directories."""
    db_path = run / "runtime" / "run_store.sqlite3"
    if db_path.is_file():
        try:
            with closing(
                sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15.0)
            ) as db:
                rows = list(
                    db.execute(
                        "SELECT job_id,kind,history_id,query_id,status,updated_at "
                        "FROM evaluation_jobs ORDER BY kind,history_id,query_id"
                    )
                )
                if rows:
                    return rows
        except sqlite3.Error:
            pass
    jobs_dir = run / "runtime" / "jobs"
    if jobs_dir.is_dir():
        out: list[tuple[str, str, str, str | None, str, str | None]] = []
        for jf in sorted(jobs_dir.glob("*.json")):
            j = as_dict(as_dict(safe_read_json(jf)).get("job"))
            if j:
                out.append(
                    (
                        str(j.get("job_id", jf.stem)),
                        str(j.get("kind", "")),
                        str(j.get("history_id", "")),
                        j.get("query_id"),
                        str(j.get("status", "unknown")),
                        j.get("updated_at"),
                    )
                )
        if out:
            return out
    return _discover_worker_job_rows(run)


def load_history_build_indexes(
    attempts: Sequence[Path],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load persisted history-build unit indexes and observed SUT spec across attempts."""
    indexes: dict[str, dict[str, Any]] = {}
    observed_sut_spec: dict[str, Any] = {}
    for attempt in attempts:
        hb_dir = attempt / "artifacts" / "canonical" / "history-builds"
        if not hb_dir.is_dir():
            continue
        for hb_path in sorted(hb_dir.glob("*.json")):
            hb_doc = safe_read_json(hb_path)
            if not isinstance(hb_doc, Mapping):
                continue
            hid = str(hb_doc.get("history_id") or "")
            if (
                not observed_sut_spec
                and isinstance(hb_doc.get("sut_spec"), Mapping)
                and hb_doc["sut_spec"]
            ):
                observed_sut_spec = dict(hb_doc["sut_spec"])
            if hid and hid not in indexes:
                indexes[hid] = extract_history_build_index(hb_doc, sanitize=redact_public_text)
    return indexes, observed_sut_spec


def load_worker_contexts(
    attempts: Sequence[Path],
    history_build_indexes: Mapping[str, Mapping[str, Any]],
) -> dict[str, tuple[dict[str, Any], ...]]:
    """Load normalized retrieved contexts from worker ``query_execution.json`` files."""
    ctxs: dict[str, tuple[dict[str, Any], ...]] = {}
    ranks: dict[str, tuple[int, float]] = {}
    for attempt in attempts:
        qe_root = attempt / "canonical-worker" / "query_eval"
        if not qe_root.is_dir():
            continue
        for qe_path in sorted(qe_root.glob("*/query_execution.json")):
            qe_doc = safe_read_json(qe_path)
            if not isinstance(qe_doc, Mapping):
                continue
            qe_qid = str(qe_doc.get("query_id") or "")
            ranked = qe_doc.get("ranked_items")
            if not qe_qid or not isinstance(ranked, list):
                continue
            cutoffs_map = qe_doc.get("cutoffs")
            has_ok = int(
                isinstance(cutoffs_map, Mapping)
                and any(
                    isinstance(c_row, Mapping)
                    and as_dict(c_row.get("evaluation")).get("status") == "succeeded"
                    for c_row in cutoffs_map.values()
                )
            )
            priority = (has_ok, qe_path.stat().st_mtime)
            if qe_qid in ranks and ranks[qe_qid] >= priority:
                continue
            hid_key = str(qe_doc.get("history_id") or "")
            units_by_id = as_dict(history_build_indexes.get(hid_key)).get("units_by_id")
            ctxs[qe_qid] = normalize_agent_memory_contexts(
                ranked,
                ContextNormalizeOptions(
                    events_by_item=qe_doc.get("events_by_item") or (),
                    sessions_by_item=qe_doc.get("context_session_ids") or (),
                    units_by_id=units_by_id,
                    sanitize=redact_public_text,
                    keep_full_content=True,
                ),
            )
            ranks[qe_qid] = priority
    return ctxs
