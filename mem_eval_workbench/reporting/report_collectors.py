"""Canonical run collector for Agent Memory and master native multi-SUT runs."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.hashing import canonical_sha256
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.metrics.failure_diagnosis import (
    ContextNormalizeOptions,
    normalize_agent_memory_contexts,
)
from mem_eval_workbench.reporting.formatters import as_dict, redact_public_text
from mem_eval_workbench.reporting.report_canonical_collector import (
    JobContext,
    contexts_from_retrieval_record,
    load_history_build_indexes,
    load_job_rows,
    load_worker_contexts,
    resolve_event_phase,
    telemetry_from_api_audit,
    telemetry_from_sut_observations,
)
from mem_eval_workbench.reporting.report_io import (
    detect_subject_type,
    is_canonical_run_dir,
    iter_jsonl,
    load_canonical_fixtures,
    mcp_report_rows,
    normalize_run_date,
    parse_iso_dt,
    questions_from_docs,
    read_json,
    safe_read_json,
)
from mem_eval_workbench.reporting.report_meta_collector import (
    HistoryTimingStore,
    assemble_agent_meta,
    record_history_build_job,
)
from mem_eval_workbench.reporting.report_models import (
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    TelemetryEvent,
)


def _build_stem_index(questions: Sequence[QuestionInfo]) -> dict[str, QuestionInfo]:
    by_stem: dict[str, QuestionInfo] = {}
    for q in questions:
        by_stem[q.query_id] = q
        by_stem[hashlib.sha256(q.query_id.encode("utf-8")).hexdigest()[:24]] = q
        by_stem[canonical_sha256({"query_id": q.query_id, "schema_version": 1})] = q
        safe_qid = re.sub(r"[^A-Za-z0-9._-]+", "_", q.query_id).strip("_")
        if safe_qid:
            by_stem[safe_qid] = q
    return by_stem


def _collect_receipt_events(receipt_dirs: Sequence[Path], ctx: JobContext) -> list[TelemetryEvent]:
    events: list[TelemetryEvent] = []
    for receipt_dir in receipt_dirs:
        cache_ledger = receipt_dir / "cache-events.jsonl"
        if cache_ledger.is_file():
            for row in iter_jsonl(cache_ledger):
                stage = str(row.get("stage", ""))
                phase = resolve_event_phase(ctx.kind, stage, row.get("phase"))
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
                        raw=row,
                    )
                )
        elif (receipt_dir / "api_audit.jsonl").is_file():
            events.extend(telemetry_from_api_audit(receipt_dir / "api_audit.jsonl", ctx))
    return events


def _parse_cutoff_row(
    row: Mapping[str, Any],
    payload: Mapping[str, Any],
    top_k: int,
    ctx_bundle: tuple[
        Path, Mapping[str, Mapping[str, Any]], Mapping[str, tuple[dict[str, Any], ...]]
    ],
    observed_arms: list[str],
) -> CutoffOutcome | None:
    base, hb_indexes, worker_ctxs = ctx_bundle
    ev = as_dict(row.get("evaluation"))
    qid = str(ev.get("query_id", ""))
    if not qid:
        return None
    arm = str(ev.get("feature_arm") or "").strip()
    if arm and arm not in observed_arms:
        observed_arms.append(arm)
    metrics = as_dict(ev.get("metrics"))
    judge = as_dict(row.get("judge"))
    answer = as_dict(row.get("answer"))
    ret_ms = metrics.get("memory_retrieval_e2e_wall_ms")
    if ret_ms is None:
        ret_ms = metrics.get("storage_recall_wall_ms")
    if ret_ms is None:
        ret_ms = as_dict(row.get("retrieval")).get("public_wall_ms")
    hid_ev = str(ev.get("history_id", ""))
    units_by_id = as_dict(hb_indexes.get(hid_ev)).get("units_by_id")
    if worker_ctxs.get(qid):
        ctx_tuple: tuple[Mapping[str, Any], ...] = tuple(worker_ctxs[qid][:top_k])
    elif isinstance(row.get("retrieval"), Mapping):
        ctx_tuple = contexts_from_retrieval_record(row["retrieval"], base, units_by_id, top_k)
    elif isinstance(payload.get("retrieved_contexts"), list) and payload["retrieved_contexts"]:
        ctx_tuple = normalize_agent_memory_contexts(
            payload["retrieved_contexts"],
            ContextNormalizeOptions(
                units_by_id=units_by_id,
                top_k=top_k,
                sanitize=redact_public_text,
                keep_full_content=True,
            ),
        )
    else:
        ctx_tuple = ()
    actual_k = metrics.get("retrieved_context_count")
    ans_ms, jdg_ms = metrics.get("answer_latency_ms"), metrics.get("judge_latency_ms")
    raw_val = ev.get("primary_metric_value")
    return CutoffOutcome(
        query_id=qid,
        source_id=str(ev.get("source_id", "")),
        history_id=hid_ev,
        top_k=top_k,
        status=str(ev.get("status", "unknown")),
        metric_name=str(ev.get("primary_metric_name", "")),
        score=float(raw_val) if raw_val is not None else None,
        passed=judge.get("passed") if judge else ev.get("judge_passed"),
        actual_k=int(actual_k) if actual_k is not None else None,
        model_answer=str(answer.get("answer", "")),
        judge_rationale=str(judge.get("rationale", "")),
        error=str(row["error"]) if row.get("error") else None,
        retrieval_seconds=float(ret_ms) / 1000.0 if ret_ms is not None else None,
        answer_seconds=float(ans_ms) / 1000.0 if ans_ms is not None else None,
        judge_seconds=float(jdg_ms) / 1000.0 if jdg_ms is not None else None,
        retrieved_contexts=ctx_tuple,
    )


def _ingest_query_result_file(
    path: Path,
    ctx_bundle: tuple[
        Path, Mapping[str, Mapping[str, Any]], Mapping[str, tuple[dict[str, Any], ...]]
    ],
    by_stem: Mapping[str, QuestionInfo],
    state: tuple[dict[tuple[str, int], CutoffOutcome], set[int], list[str], dict[str, str]],
) -> None:
    outcomes, observed_cutoffs, observed_arms, corrupt_by_qid = state
    try:
        payload = read_json(path)
        if not isinstance(payload, Mapping):
            raise ValueError("query-result payload is not a JSON object")
        cutoffs_map = payload.get("cutoffs")
        if cutoffs_map is not None and not isinstance(cutoffs_map, Mapping):
            raise ValueError("query-result cutoffs must be a JSON object")
    except (OSError, ValueError) as exc:
        matched_q = by_stem.get(path.stem)
        if matched_q is not None:
            corrupt_by_qid[matched_q.query_id] = (
                f"corrupt_artifact: {path.name}: {type(exc).__name__}"
            )
        return
    for depth_str, row in (cutoffs_map or {}).items():
        if not isinstance(row, Mapping):
            continue
        try:
            top_k = int(depth_str)
        except (TypeError, ValueError):
            continue
        observed_cutoffs.add(top_k)
        outcome = _parse_cutoff_row(row, payload, top_k, ctx_bundle, observed_arms)
        if outcome is None:
            continue
        key = (outcome.query_id, top_k)
        if key not in outcomes or outcomes[key].status != "succeeded":
            outcomes[key] = outcome


def _collect_query_results(
    search_roots: Sequence[Path],
    questions: Sequence[QuestionInfo],
    history_build_indexes: Mapping[str, Mapping[str, Any]],
    worker_ctxs: Mapping[str, tuple[dict[str, Any], ...]],
) -> tuple[dict[tuple[str, int], CutoffOutcome], set[int], list[str], dict[str, str]]:
    outcomes: dict[tuple[str, int], CutoffOutcome] = {}
    observed_cutoffs: set[int] = set()
    observed_arms: list[str] = []
    corrupt_by_qid: dict[str, str] = {}
    by_stem = _build_stem_index(questions)
    state = (outcomes, observed_cutoffs, observed_arms, corrupt_by_qid)
    for base in search_roots:
        qr_dir = base / "artifacts" / "canonical" / "query-results"
        if not qr_dir.is_dir():
            continue
        bundle = (base, history_build_indexes, worker_ctxs)
        for path in sorted(qr_dir.glob("*.json")):
            _ingest_query_result_file(path, bundle, by_stem, state)
    return outcomes, observed_cutoffs, observed_arms, corrupt_by_qid


def _fill_missing_outcome_from_job(
    outcomes_by_key: dict[tuple[str, int], CutoffOutcome],
    outcome_path: Path,
    ctx: JobContext,
    fallback_status: str,
) -> None:
    out_doc = safe_read_json(outcome_path)
    if not isinstance(out_doc, Mapping) or not ctx.qid:
        return
    raw_st = str(out_doc.get("status", fallback_status))
    raw_err = str(out_doc.get("error", "")) or None
    if raw_st == "succeeded":
        eff_st = "failed"
        eff_err: str | None = (
            raw_err
            or "missing_or_corrupt_query_result: outcome.json reported succeeded "
            "without valid query-results artifact"
        )
    else:
        eff_st, eff_err = raw_st, raw_err
    for top_k in ctx.cutoffs:
        if (ctx.qid, top_k) not in outcomes_by_key:
            outcomes_by_key[(ctx.qid, top_k)] = CutoffOutcome(
                query_id=ctx.qid,
                source_id=ctx.src,
                history_id=ctx.hid,
                top_k=top_k,
                status=eff_st,
                error=eff_err,
            )


def _apply_corrupt_outcomes(
    outcomes_by_key: dict[tuple[str, int], CutoffOutcome],
    corrupt_by_qid: Mapping[str, str],
    questions: Sequence[QuestionInfo],
    cutoffs: tuple[int, ...],
) -> None:
    questions_by_id = {q.query_id: q for q in questions}
    for corrupt_qid, corrupt_err in corrupt_by_qid.items():
        mq = questions_by_id.get(corrupt_qid)
        if mq is None:
            continue
        for top_k in cutoffs:
            existing = outcomes_by_key.get((corrupt_qid, top_k))
            if existing is None or existing.status != "succeeded":
                outcomes_by_key[(corrupt_qid, top_k)] = CutoffOutcome(
                    query_id=mq.query_id,
                    source_id=mq.source_id,
                    history_id=mq.history_id,
                    top_k=top_k,
                    status="failed",
                    error=corrupt_err,
                )


def _collect_worker_jobs_and_events(
    attempts: Sequence[Path],
    source_by_history: Mapping[str, str],
    cutoffs: tuple[int, ...],
    outcomes_by_key: dict[tuple[str, int], CutoffOutcome],
) -> tuple[HistoryTimingStore, list[TelemetryEvent], list[datetime], list[datetime]]:
    store = HistoryTimingStore()
    all_events: list[TelemetryEvent] = []
    started_dts: list[datetime] = []
    ended_dts: list[datetime] = []
    for run in attempts:
        for job_id, kind, hid, qid, status, updated_at in load_job_rows(run):
            src = source_by_history.get(hid, "")
            folder = run / "canonical-worker" / kind / job_id
            claim_doc = as_dict(safe_read_json(run / "runtime" / "jobs" / f"{job_id}.json", {}))
            claimed_dt = parse_iso_dt(as_dict(claim_doc.get("job")).get("updated_at"))
            ended_dt = (
                parse_iso_dt(updated_at)
                if status in {"succeeded", "failed", "blocked", "cancelled"}
                else None
            )
            if claimed_dt:
                started_dts.append(claimed_dt)
            if ended_dt:
                ended_dts.append(ended_dt)
            am_doc = (
                record_history_build_job(store, hid, status, folder, (claimed_dt, ended_dt))
                if kind == "history_build"
                else {}
            )
            receipt_dirs = [folder]
            rec_dir = run / "qa-recovery" / job_id
            if kind == "query_eval" and rec_dir.is_dir():
                receipt_dirs.append(rec_dir)
            job_ctx = JobContext(kind=kind, src=src, hid=hid, qid=qid, cutoffs=cutoffs)
            job_events = _collect_receipt_events(receipt_dirs, job_ctx)
            all_events.extend(job_events)
            if not job_events and kind == "history_build" and am_doc.get("observations"):
                all_events.extend(telemetry_from_sut_observations(am_doc["observations"], job_ctx))
            if kind == "query_eval" and qid and (folder / "outcome.json").is_file():
                _fill_missing_outcome_from_job(
                    outcomes_by_key, folder / "outcome.json", job_ctx, status
                )
    return store, all_events, started_dts, ended_dts


def collect_agent_memory_run(
    run_dir: str | Path,
    *,
    include: Sequence[str | Path] = (),
    run_spec_override: Mapping[str, Any] | None = None,
) -> SubjectRunData:
    """Collect canonical artifacts and telemetry from an Agent Memory or native multi-SUT run."""
    root = Path(run_dir).resolve()
    attempts = [root, *[Path(item).resolve() for item in include]]
    spec = dict(run_spec_override or {}) or dict(
        as_dict(safe_read_json(root / "run-spec.json", {}))
    )
    manifest = as_dict(safe_read_json(root / "mini8-selection-manifest.json", {}))
    canonical_dir = root / "artifacts" / "canonical"
    selection_doc = as_dict(safe_read_json(canonical_dir / "selection.json", {}))
    launcher_doc = as_dict(safe_read_json(root / "runtime" / "canonical-launcher.json", {}))

    history_docs, query_docs = load_canonical_fixtures(canonical_dir)
    questions = questions_from_docs(query_docs, history_docs)
    source_by_history = {hid: str(doc["source_id"]) for hid, doc in history_docs.items()}
    hb_indexes, observed_sut_spec = load_history_build_indexes(attempts)
    worker_ctxs = load_worker_contexts(attempts, hb_indexes)

    search_roots = list(attempts) + [
        a / "qa-recovery"
        for a in attempts
        if (a / "qa-recovery" / "artifacts" / "canonical" / "query-results").is_dir()
    ]
    outcomes_by_key, observed_cutoffs, observed_arms, corrupt_by_qid = _collect_query_results(
        search_roots, questions, hb_indexes, worker_ctxs
    )
    spec_cg = as_dict(spec.get("config_group"))
    raw_cutoffs = spec_cg.get("cutoffs") or spec.get("scored_cutoffs")
    cutoffs = tuple(sorted(int(c) for c in (raw_cutoffs or observed_cutoffs or (50,))))
    primary_cutoff = int(spec_cg.get("primary_cutoff") or (50 if 50 in cutoffs else cutoffs[-1]))
    _apply_corrupt_outcomes(outcomes_by_key, corrupt_by_qid, questions, cutoffs)

    store, all_events, started_dts, ended_dts = _collect_worker_jobs_and_events(
        attempts, source_by_history, cutoffs, outcomes_by_key
    )
    histories = tuple(
        HistoryInfo(
            history_id=hid,
            source_id=str(doc["source_id"]),
            event_count=len(doc["history"]["events"]),
            build_seconds=store.build_seconds.get(hid),
            status=store.status.get(hid, "unknown"),
            turn_ack_ms=tuple(store.turn_ack_ms.get(hid, ())),
            turn_ready_ms=tuple(store.turn_ready_ms.get(hid, ())),
            deferred_build_wall_ms=store.deferred_ms.get(hid),
            has_queued_state=bool(store.has_queued.get(hid, False)),
            write_granularity="turn",
            write_reused=bool(store.reused.get(hid, False)),
        )
        for hid, doc in sorted(history_docs.items())
    )
    if not started_dts and isinstance(launcher_doc.get("started_at"), str):
        dt = parse_iso_dt(launcher_doc["started_at"])
        if dt:
            started_dts.append(dt)
    if not ended_dts and isinstance(launcher_doc.get("finished_at"), str):
        dt = parse_iso_dt(launcher_doc["finished_at"])
        if dt:
            ended_dts.append(dt)
    started_iso = (
        min(started_dts).astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")
        if started_dts
        else None
    )
    finished_iso = (
        max(ended_dts).astimezone(SHANGHAI_TZ).isoformat(timespec="seconds") if ended_dts else None
    )
    total_wall = (
        max(0.0, (max(ended_dts) - min(started_dts)).total_seconds())
        if (started_dts and ended_dts)
        else None
    )
    subject_meta, cg_meta = assemble_agent_meta(
        root,
        attempts,
        spec,
        {
            "sut_spec": observed_sut_spec,
            "arms": observed_arms,
            "cutoffs": cutoffs,
            "primary_cutoff": primary_cutoff,
        },
    )
    run_status = as_dict(safe_read_json(root / "run-status.json", {}))
    if run_status.get("completion_reason"):
        subject_meta["completion_reason"] = str(run_status["completion_reason"])
    if run_status.get("time_limit_seconds") is not None:
        subject_meta["time_limit_seconds"] = float(run_status["time_limit_seconds"])
    fallback_date = (
        min(started_dts).astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
        if started_dts
        else datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    )
    sel_digest = str(
        manifest.get("selection_digest")
        or as_dict(spec.get("selection")).get("selection_digest")
        or selection_doc.get("selection_digest")
        or ""
    )
    sel_key = str(
        manifest.get("selection_key")
        or as_dict(spec.get("selection")).get("selection_key")
        or (f"canonical-{sel_digest[:12]}" if sel_digest else "")
    )
    identity = as_dict(safe_read_json(root / "mini8-run.json", {}))
    return SubjectRunData(
        subject=subject_meta,
        config_group=cg_meta,
        selection={"selection_key": sel_key, "selection_digest": sel_digest},
        run_id=str(
            spec.get("run_id")
            or identity.get("run_id")
            or selection_doc.get("run_id")
            or launcher_doc.get("run_id")
            or root.name
        ),
        run_date=normalize_run_date(spec.get("run_date"), fallback_date),
        started_at=started_iso,
        finished_at=finished_iso,
        total_wall_seconds=total_wall,
        cutoffs=cutoffs,
        primary_cutoff=primary_cutoff,
        histories=histories,
        questions=questions,
        outcomes=tuple(outcomes_by_key.values()),
        events=tuple(all_events),
        history_build_indexes=hb_indexes,
    )


__all__ = [
    "collect_agent_memory_run",
    "detect_subject_type",
    "is_canonical_run_dir",
    "iter_jsonl",
    "load_canonical_fixtures",
    "mcp_report_rows",
    "normalize_run_date",
    "parse_iso_dt",
    "questions_from_docs",
    "read_json",
    "safe_read_json",
]
