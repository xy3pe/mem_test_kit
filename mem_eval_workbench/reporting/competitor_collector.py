"""Legacy competitor run directory collector (scores/*/result.json layout)."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.metrics.failure_diagnosis import (
    normalize_competitor_contexts,
)
from mem_eval.metrics.latency_stats import is_finite_number
from mem_eval_workbench.reporting.formatters import as_dict, redact_public_text
from mem_eval_workbench.reporting.report_collectors import (
    iter_jsonl,
    load_canonical_fixtures,
    normalize_run_date,
    questions_from_docs,
    read_json,
    safe_read_json,
)
from mem_eval_workbench.reporting.report_diagnostics import (
    STAGE_TO_PHASE,
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    TelemetryEvent,
)


def _locate_canonical_dir(
    root: Path,
    frozen_dir: str | Path | None,
    spec: Mapping[str, Any],
) -> Path:
    if (root / "artifacts" / "canonical" / "histories").is_dir():
        return root / "artifacts" / "canonical"
    if frozen_dir is not None:
        return Path(frozen_dir).resolve() / "artifacts" / "canonical"
    if spec.get("frozen_dir"):
        return Path(str(spec["frozen_dir"])).resolve() / "artifacts" / "canonical"
    raise FileNotFoundError(
        f"Cannot locate canonical fixtures for competitor run {root}; pass --frozen-dir"
    )


def _load_history_timings(
    root: Path,
) -> tuple[dict[str, float], dict[str, str], dict[str, list[float]], dict[str, str]]:
    build_sec: dict[str, float] = {}
    status_map: dict[str, str] = {}
    ack_ms: dict[str, list[float]] = defaultdict(list)
    gran_map: dict[str, str] = {}
    for path in sorted(root.glob("history-*.json")):
        item = safe_read_json(path)
        if not isinstance(item, Mapping) or "history" not in item:
            continue
        hid = str(item["history"])
        status_map[hid] = str(item.get("status", "unknown"))
        if isinstance(item.get("wall_ms"), (int, float)):
            build_sec[hid] = float(item["wall_ms"]) / 1000.0
        elif isinstance(item.get("seconds"), (int, float)):
            build_sec[hid] = float(item["seconds"])
        raw_batches = item.get("batches")
        if isinstance(raw_batches, list) and raw_batches:
            gran_map[hid] = "batch"
            for batch in raw_batches:
                if not isinstance(batch, Mapping):
                    continue
                b_size = int(batch.get("size") or 0)
                b_ms = batch.get("wall_ms")
                if b_size > 0 and is_finite_number(b_ms) and float(b_ms) >= 0.0:
                    ack_ms[hid].extend([float(b_ms) / b_size] * b_size)
    return build_sec, status_map, ack_ms, gran_map


def _load_evidence_files(root: Path) -> tuple[dict[str, float], dict[str, list[dict[str, Any]]]]:
    ret_sec: dict[str, float] = {}
    hits_by_qid: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(root.glob("evidence-*.json")):
        item = safe_read_json(path)
        if not isinstance(item, Mapping) or "query" not in item:
            continue
        qid = str(item["query"])
        if isinstance(item.get("wall_ms"), (int, float)):
            ret_sec[qid] = float(item["wall_ms"]) / 1000.0
        elif isinstance(item.get("seconds"), (int, float)):
            ret_sec[qid] = float(item["seconds"])
        if isinstance(item.get("hits"), list):
            hits_by_qid[qid] = item["hits"]
    return ret_sec, hits_by_qid


def _collect_root_events(root: Path, source_by_history: Mapping[str, str]) -> list[TelemetryEvent]:
    events: list[TelemetryEvent] = []
    if (root / "cache-events.jsonl").is_file():
        for row in iter_jsonl(root / "cache-events.jsonl"):
            stage = str(row.get("stage", "embedding"))
            phase = str(
                row.get("phase") or ("history_build" if not row.get("query_id") else "retrieval")
            )
            hid = row.get("history_id") or row.get("history")
            qid = row.get("query_id") or row.get("query")
            src = str(
                row.get("source_id")
                or row.get("source")
                or (source_by_history.get(str(hid), "") if hid else "")
            )
            events.append(
                TelemetryEvent(
                    stage=stage,
                    phase=phase,
                    source_id=src,
                    history_id=str(hid) if hid else None,
                    query_id=str(qid) if qid else None,
                    top_k=int(row["top_k"]) if row.get("top_k") is not None else None,
                    raw=row,
                )
            )
    elif (root / "embedding.jsonl").is_file():
        for row in iter_jsonl(root / "embedding.jsonl"):
            phase = "history_build" if row.get("stage") == "ingest" else "retrieval"
            texts = int(row.get("texts", 0) or 0)
            adapted = {
                "stage": "embedding",
                "phase": phase,
                "upstream": 1,
                "lookups": 0,
                "hits": 0,
                "misses": 0,
                "bypass": texts,
                "input_items": texts,
                "upstream_items": texts,
                "usage": row.get("usage") or {},
                "status": row.get("status", 200),
            }
            events.append(
                TelemetryEvent(
                    stage="embedding",
                    phase=phase,
                    source_id=str(row.get("source", "")),
                    history_id=str(row["history"]) if row.get("history") else None,
                    query_id=str(row["query"]) if row.get("query") else None,
                    top_k=None,
                    raw=adapted,
                )
            )
    return events


def _collect_score_results(
    root: Path,
    questions: tuple[QuestionInfo, ...],
    ret_sec_map: Mapping[str, float],
    hits_by_qid: Mapping[str, list[dict[str, Any]]],
) -> tuple[dict[tuple[str, int], CutoffOutcome], set[int], list[TelemetryEvent]]:
    outcomes: dict[tuple[str, int], CutoffOutcome] = {}
    observed_cutoffs: set[int] = set()
    events: list[TelemetryEvent] = []
    by_slug = {hashlib.sha256(q.query_id.encode("utf-8")).hexdigest()[:24]: q for q in questions}
    for result_path in sorted(root.glob("scores/*/*/result.json")):
        try:
            row = read_json(result_path)
            if not isinstance(row, Mapping):
                raise ValueError("competitor score result is not a JSON object")
            qid, hid, src, k = (
                str(row["query"]),
                str(row["history"]),
                str(row["source"]),
                int(row["depth"]),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _record_corrupt_score(result_path, exc, by_slug, outcomes, observed_cutoffs)
            continue
        observed_cutoffs.add(k)
        outcomes[(qid, k)] = _build_competitor_outcome(
            row, (qid, hid, src, k), ret_sec_map, hits_by_qid
        )
        for ev in iter_jsonl(result_path.with_name("cache-events.jsonl")):
            stage = str(ev.get("stage", ""))
            phase = (
                stage
                if stage in ("answer", "judge")
                else str(ev.get("phase") or STAGE_TO_PHASE.get(stage, "answer"))
            )
            events.append(
                TelemetryEvent(
                    stage=stage,
                    phase=phase,
                    source_id=src,
                    history_id=hid,
                    query_id=qid,
                    top_k=k,
                    raw=ev,
                )
            )
    return outcomes, observed_cutoffs, events


def _record_corrupt_score(
    result_path: Path,
    exc: Exception,
    by_slug: Mapping[str, QuestionInfo],
    outcomes: dict[tuple[str, int], CutoffOutcome],
    observed_cutoffs: set[int],
) -> None:
    matched_q = by_slug.get(result_path.parent.parent.name)
    try:
        inferred_k = int(result_path.parent.name)
    except ValueError:
        inferred_k = None
    if matched_q is not None and inferred_k is not None:
        observed_cutoffs.add(inferred_k)
        outcomes[(matched_q.query_id, inferred_k)] = CutoffOutcome(
            query_id=matched_q.query_id,
            source_id=matched_q.source_id,
            history_id=matched_q.history_id,
            top_k=inferred_k,
            status="failed",
            error=f"corrupt_artifact: {result_path.name}: {type(exc).__name__}",
        )


def _build_competitor_outcome(
    row: Mapping[str, Any],
    key_tuple: tuple[str, str, str, int],
    ret_sec_map: Mapping[str, float],
    hits_by_qid: Mapping[str, list[dict[str, Any]]],
) -> CutoffOutcome:
    qid, hid, src, k = key_tuple
    judge = as_dict(row.get("judge"))
    ans_ms = row.get("answer_latency_ms")
    jdg_ms = row.get("judge_latency_ms")
    ret_ms = row.get("retrieval_latency_ms")
    raw_ctxs = hits_by_qid.get(qid) or (
        row["retrieved_contexts"] if isinstance(row.get("retrieved_contexts"), list) else []
    )
    comp_ctxs = (
        normalize_competitor_contexts(
            raw_ctxs,
            top_k=k,
            sanitize=redact_public_text,
            keep_full_content=True,
        )
        if raw_ctxs
        else ()
    )
    return CutoffOutcome(
        query_id=qid,
        source_id=src,
        history_id=hid,
        top_k=k,
        status=str(row.get("status", "unknown")),
        metric_name=str(judge.get("primary_metric_name", "")),
        score=float(judge["primary_metric_value"])
        if judge.get("primary_metric_value") is not None
        else None,
        passed=judge.get("passed"),
        actual_k=int(row["actual_k"]) if row.get("actual_k") is not None else None,
        model_answer=str(row.get("answer", "")),
        judge_rationale=str(judge.get("rationale", "")),
        error=str(row["error"]) if row.get("error") else None,
        retrieval_seconds=float(ret_ms) / 1000.0
        if isinstance(ret_ms, (int, float))
        else ret_sec_map.get(qid),
        answer_seconds=float(ans_ms) / 1000.0 if isinstance(ans_ms, (int, float)) else None,
        judge_seconds=float(jdg_ms) / 1000.0 if isinstance(jdg_ms, (int, float)) else None,
        retrieved_contexts=comp_ctxs,
    )


def collect_competitor_run(
    run_dir: str | Path,
    *,
    frozen_dir: str | Path | None = None,
    run_spec_override: Mapping[str, Any] | None = None,
) -> SubjectRunData:
    """Collect metrics and per-question telemetry from a legacy competitor run directory."""
    root = Path(run_dir).resolve()
    spec = dict(run_spec_override or {}) or dict(
        as_dict(safe_read_json(root / "run-spec.json", {}))
    )
    identity = as_dict(safe_read_json(root / "identity.json", {}))
    canonical_dir = _locate_canonical_dir(root, frozen_dir, spec)

    history_docs, query_docs = load_canonical_fixtures(canonical_dir)
    questions = questions_from_docs(query_docs, history_docs)
    source_by_history = {hid: str(doc["source_id"]) for hid, doc in history_docs.items()}

    build_sec, hist_status, ack_ms, gran_map = _load_history_timings(root)
    ret_sec_map, hits_by_qid = _load_evidence_files(root)
    all_events = _collect_root_events(root, source_by_history)
    outcomes_by_key, observed_cutoffs, score_events = _collect_score_results(
        root, questions, ret_sec_map, hits_by_qid
    )
    all_events.extend(score_events)

    spec_cg = as_dict(spec.get("config_group"))
    raw_cutoffs = spec_cg.get("cutoffs") or identity.get("cutoffs")
    cutoffs = tuple(sorted(int(c) for c in (raw_cutoffs or observed_cutoffs or (50,))))
    primary_cutoff = int(spec_cg.get("primary_cutoff") or (50 if 50 in cutoffs else cutoffs[-1]))

    histories = tuple(
        HistoryInfo(
            history_id=hid,
            source_id=str(doc["source_id"]),
            event_count=len(doc["history"]["events"]),
            build_seconds=build_sec.get(hid),
            status=hist_status.get(hid, "unknown"),
            turn_ack_ms=tuple(ack_ms.get(hid, ())),
            write_granularity=gran_map.get(hid, "batch"),
        )
        for hid, doc in sorted(history_docs.items())
    )
    spec_subject = as_dict(spec.get("subject"))
    system_name = str(spec_subject.get("subject_name") or identity.get("system") or root.name)
    subject_meta: dict[str, Any] = {
        "subject_id": spec_subject.get("subject_id") or system_name.lower(),
        "subject_name": system_name,
        "subject_type": "competitor",
        "repository": spec_subject.get("repository", ""),
        "commit": spec_subject.get("commit") or identity.get("commit") or "",
        "kit_commit": spec_subject.get("kit_commit", ""),
    }
    run_status = as_dict(safe_read_json(root / "run-status.json", {}))
    if run_status.get("completion_reason"):
        subject_meta["completion_reason"] = str(run_status["completion_reason"])
    if run_status.get("time_limit_seconds") is not None:
        subject_meta["time_limit_seconds"] = float(run_status["time_limit_seconds"])

    cg_meta = (
        dict(spec_cg)
        if spec_cg
        else {
            "name": f"{system_name.lower()}_default",
            "description": "",
            "method_fingerprint": "",
            "deployment_id": "",
            "cutoffs": list(cutoffs),
            "primary_cutoff": primary_cutoff,
            "workers": 1,
            "llm": {},
            "embedding": {
                "model": identity.get("embedding", ""),
                "dimensions": 1024,
                "digest": identity.get("digest", ""),
            },
            "system_params": {},
            "cache_policy": {},
        }
    )
    timing = as_dict(safe_read_json(root / "timing.json", {}))
    total_wall = timing.get("total_wall_seconds")
    if total_wall is None:
        parts = [v for v in build_sec.values() if v is not None]
        parts += [v for v in ret_sec_map.values() if v is not None]
        parts += [
            (item.answer_seconds or 0.0) + (item.judge_seconds or 0.0)
            for item in outcomes_by_key.values()
        ]
        total_wall = sum(parts) if parts else None

    run_date = normalize_run_date(
        spec.get("run_date"), datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    )
    sel_spec = as_dict(spec.get("selection"))
    return SubjectRunData(
        subject=subject_meta,
        config_group=cg_meta,
        selection={
            "selection_key": sel_spec.get("selection_key", ""),
            "selection_digest": identity.get("selection") or sel_spec.get("selection_digest", ""),
        },
        run_id=str(spec.get("run_id") or f"competitor-{system_name.lower()}-{run_date}"),
        run_date=run_date,
        started_at=timing.get("started_at"),
        finished_at=timing.get("finished_at"),
        total_wall_seconds=total_wall,
        cutoffs=cutoffs,
        primary_cutoff=primary_cutoff,
        histories=histories,
        questions=questions,
        outcomes=tuple(outcomes_by_key.values()),
        events=tuple(all_events),
    )


__all__ = ["collect_competitor_run"]
