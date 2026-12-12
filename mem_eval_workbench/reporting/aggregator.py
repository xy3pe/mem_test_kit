"""Six-section daily evaluation report aggregator (pure in-memory computation)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from mem_eval.common.hashing import canonical_sha256
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.metrics.failure_diagnosis import (
    DiagnosisInput,
    diagnose_question,
    summarize_failure_diagnoses,
)
from mem_eval.metrics.latency_stats import is_finite_number
from mem_eval_workbench.reporting.aggregator_latency import (
    QueryDurationCollector,
    assemble_latency_section,
    build_duration_row,
    record_primary_duration_samples,
)
from mem_eval_workbench.reporting.aggregator_telemetry import (
    aggregate_telemetry,
    build_section4_and_6,
    resolve_stage_tokens,
)
from mem_eval_workbench.reporting.formatters import redact_public_text, round_opt
from mem_eval_workbench.reporting.migrations import DAILY_REPORT_SCHEMA_VERSION
from mem_eval_workbench.reporting.report_diagnostics import (
    DAILY_REPORT_KIND,
    CutoffOutcome,
    QuestionInfo,
    SubjectRunData,
    accuracy_summary_for_outcomes,
    build_write_latency_profile,
    empty_token_bucket,
    format_result_label,
)
from mem_eval_workbench.reporting.theme import DATASET_LABELS


def _build_section3(
    data: SubjectRunData,
    questions_ordered: Sequence[QuestionInfo],
    cutoffs: tuple[int, ...],
    primary_cutoff: int,
    outcomes_by_key: Mapping[tuple[str, int], CutoffOutcome],
) -> tuple[dict[str, Any], dict[str, Any]]:
    full_outcomes: list[CutoffOutcome] = []
    for q in questions_ordered:
        for k in cutoffs:
            full_outcomes.append(
                outcomes_by_key.get((q.query_id, k))
                or CutoffOutcome(
                    query_id=q.query_id,
                    source_id=q.source_id,
                    history_id=q.history_id,
                    top_k=k,
                    status="missing",
                    error="missing outcome artifact",
                )
            )
    by_cutoff = [
        {
            "top_k": k,
            **accuracy_summary_for_outcomes(
                [item for item in full_outcomes if item.top_k == k], len(questions_ordered)
            ),
        }
        for k in cutoffs
    ]
    primary_outcomes = [item for item in full_outcomes if item.top_k == primary_cutoff]
    overall_accuracy = {
        **accuracy_summary_for_outcomes(primary_outcomes, len(questions_ordered)),
        "by_cutoff": by_cutoff,
    }
    rows: list[dict[str, Any]] = []
    idx = 0
    for q in questions_ordered:
        hist_index = data.history_build_indexes.get(q.history_id)
        for k in cutoffs:
            idx += 1
            outcome = outcomes_by_key.get((q.query_id, k)) or CutoffOutcome(
                query_id=q.query_id,
                source_id=q.source_id,
                history_id=q.history_id,
                top_k=k,
                status="missing",
                error="missing outcome artifact",
            )
            rows.append(_build_question_result_row(idx, q, outcome, primary_cutoff, hist_index))
    diag_summary = summarize_failure_diagnoses(rows, primary_cutoff=primary_cutoff)
    return (
        {
            "primary_cutoff": primary_cutoff,
            "overall_accuracy": overall_accuracy,
            "failure_diagnosis_summary": diag_summary,
            "questions": rows,
        },
        overall_accuracy,
    )


def _build_question_result_row(
    idx: int,
    q: QuestionInfo,
    outcome: CutoffOutcome,
    primary_cutoff: int,
    hist_index: Mapping[str, Any] | None,
) -> dict[str, Any]:
    redacted_q = redact_public_text(q.question)
    redacted_refs = [redact_public_text(a) for a in q.reference_answers]
    redacted_rubrics = [redact_public_text(r) for r in q.rubric_items]
    redacted_ans = redact_public_text(outcome.model_answer)
    redacted_judge = redact_public_text(outcome.judge_rationale)
    redacted_err = redact_public_text(outcome.error) if outcome.error else None
    evidence_check, diagnosis, compact_contexts = diagnose_question(
        DiagnosisInput(
            status=outcome.status,
            passed=outcome.passed,
            score=outcome.score,
            error=redacted_err,
            top_k=outcome.top_k,
            canonical_family=q.canonical_family,
            raw_family=q.raw_family,
            question=redacted_q,
            reference_answers=redacted_refs,
            model_answer=redacted_ans,
            gold_events=q.gold_events,
            retrieved_contexts=outcome.retrieved_contexts,
            history_build_index=hist_index,
        )
    )
    return {
        "index": idx,
        "source_id": q.source_id,
        "dataset_name": DATASET_LABELS.get(q.source_id, q.source_id),
        "query_id": q.query_id,
        "history_id": q.history_id,
        "canonical_family": q.canonical_family,
        "raw_family": q.raw_family,
        "top_k": outcome.top_k,
        "is_primary_cutoff": outcome.top_k == primary_cutoff,
        "status": outcome.status,
        "metric_name": outcome.metric_name,
        "score": round_opt(outcome.score, 6),
        "passed": outcome.passed,
        "result_label": format_result_label(outcome),
        "actual_k": outcome.actual_k,
        "question": redacted_q,
        "question_time": q.question_time,
        "reference_answers": redacted_refs,
        "rubric_items": redacted_rubrics,
        "model_answer": redacted_ans,
        "judge_rationale": redacted_judge,
        "error": redacted_err,
        "diagnosis": diagnosis,
        "evidence_check": evidence_check,
        "retrieved_contexts": compact_contexts,
    }


_HIST_TOK_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "logical_total_tokens",
    "embedding_tokens",
)
_LLM_TOK_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens", "logical_total_tokens")


def _build_token_row(
    q: QuestionInfo,
    *,
    top_k: int,
    shared_by: int,
    num_cutoffs: int,
    buckets: tuple[Mapping[str, Any], ...],
) -> dict[str, Any]:
    h_tok, r_tok, a_tok, j_tok = buckets
    hist_div = shared_by * num_cutoffs
    h_alloc = {field_k: round(h_tok[field_k] / hist_div, 2) for field_k in _HIST_TOK_FIELDS}
    r_alloc = {field_k: round(r_tok[field_k] / num_cutoffs, 2) for field_k in _HIST_TOK_FIELDS}
    q_llm = round(r_alloc["total_tokens"] + a_tok["total_tokens"] + j_tok["total_tokens"], 2)
    q_llm_log = round(
        r_alloc["logical_total_tokens"]
        + a_tok["logical_total_tokens"]
        + j_tok["logical_total_tokens"],
        2,
    )
    return {
        "source_id": q.source_id,
        "dataset_name": DATASET_LABELS.get(q.source_id, q.source_id),
        "query_id": q.query_id,
        "history_id": q.history_id,
        "history_shared_by": shared_by,
        "top_k": top_k,
        "stages": {
            "history_build_raw": {k: h_tok[k] for k in _HIST_TOK_FIELDS},
            "history_build_allocated": h_alloc,
            "retrieval": r_alloc,
            "answer": {k: a_tok[k] for k in _LLM_TOK_FIELDS},
            "judge": {k: j_tok[k] for k in _LLM_TOK_FIELDS},
        },
        "query_llm_total_tokens": q_llm,
        "query_llm_logical_total_tokens": q_llm_log,
        "allocated_llm_total_tokens": round(h_alloc["total_tokens"] + q_llm, 2),
        "allocated_llm_logical_total_tokens": round(h_alloc["logical_total_tokens"] + q_llm_log, 2),
        "allocated_embedding_tokens": round(
            h_alloc["embedding_tokens"] + r_alloc["embedding_tokens"], 2
        ),
    }


def _build_section1(
    data: SubjectRunData,
    questions_ordered: Sequence[QuestionInfo],
    history_count: int,
) -> dict[str, Any]:
    subj = data.subject
    sec1: dict[str, Any] = {
        "subject_id": str(subj.get("subject_id", "unknown")),
        "subject_name": str(subj.get("subject_name", "Unknown")),
        "subject_type": str(subj.get("subject_type", "agent_memory")),
        "repository": str(subj.get("repository", "")),
        "commit": str(subj.get("commit", "")),
        "kit_commit": str(subj.get("kit_commit", "")),
        "run_id": data.run_id,
        "run_date": data.run_date,
        "started_at": data.started_at,
        "finished_at": data.finished_at,
        "total_wall_seconds": round_opt(data.total_wall_seconds, 3),
        "selection": {
            "selection_key": str(data.selection.get("selection_key", "")),
            "selection_digest": str(data.selection.get("selection_digest", "")),
            "dataset_count": len({q.source_id for q in questions_ordered}),
            "history_count": history_count,
            "question_count": len(questions_ordered),
            "event_count": sum(h.event_count for h in data.histories),
            "datasets": sorted({q.source_id for q in questions_ordered}),
        },
    }
    for str_key in ("access_mode", "sut_repo", "ref", "sut_branch", "sut_mr", "completion_reason"):
        if subj.get(str_key):
            sec1[str_key] = str(subj[str_key])
    if "mcp_calls" in subj:
        sec1["mcp_calls"] = subj["mcp_calls"]
    if subj.get("is_custom_branch"):
        sec1["is_custom_branch"] = True
    if "is_official_main" in subj:
        sec1["is_official_main"] = bool(subj["is_official_main"])
    if subj.get("time_limit_seconds") is not None:
        sec1["time_limit_seconds"] = round_opt(subj["time_limit_seconds"], 1)
    return sec1


def _build_section2(
    data: SubjectRunData, cutoffs: tuple[int, ...], primary_cutoff: int
) -> dict[str, Any]:
    cg = data.config_group
    sec2: dict[str, Any] = {
        "config_group": str(cg.get("name") or cg.get("config_group") or "default"),
        "description": str(cg.get("description", "")),
        "method_fingerprint": str(cg.get("method_fingerprint", "")),
        "deployment_id": str(cg.get("deployment_id", "")),
        "cutoffs": list(cutoffs),
        "primary_cutoff": primary_cutoff,
        "workers": cg.get("workers"),
        "llm": dict(cg.get("llm") or {}),
        "embedding": dict(cg.get("embedding") or {}),
        "system_params": dict(cg.get("system_params") or {}),
        "cache_policy": dict(cg.get("cache_policy") or {}),
    }
    for opt_key in ("qa_llm", "judge_llm", "profile_metadata"):
        if isinstance(cg.get(opt_key), Mapping):
            sec2[opt_key] = dict(cg[opt_key])
    return sec2


def build_daily_report(
    data: SubjectRunData,
    *,
    generated_at: str | None = None,
    origin: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the canonical 6-section daily evaluation report for one subject run."""
    now_iso = generated_at or datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    histories_by_id = {h.history_id: h for h in data.histories}
    questions_ordered = sorted(data.questions, key=lambda q: (q.source_id, q.query_id))
    queries_per_history: Counter[str] = Counter(q.history_id for q in questions_ordered)

    cutoffs = tuple(sorted(set(data.cutoffs))) or (50,)
    primary_cutoff = data.primary_cutoff if data.primary_cutoff in cutoffs else cutoffs[-1]
    outcomes_by_key = {(item.query_id, item.top_k): item for item in data.outcomes}

    sec3, overall_accuracy = _build_section3(
        data, questions_ordered, cutoffs, primary_cutoff, outcomes_by_key
    )
    agg = aggregate_telemetry(
        data.events, list(histories_by_id), [q.query_id for q in questions_ordered]
    )
    write_profile, hist_samples = build_write_latency_profile(data.histories, agg.history_latency)
    col = QueryDurationCollector()
    col.stage_samples["history_build"] = hist_samples

    has_run_ret_tel = any(
        ev.phase == "retrieval" and is_finite_number(ev.raw.get("wall_ms")) for ev in data.events
    )
    num_cutoffs = len(cutoffs)
    token_rows: list[dict[str, Any]] = []
    duration_rows: list[dict[str, Any]] = []
    for q in questions_ordered:
        shared_by = max(1, queries_per_history[q.history_id])
        h_tok = agg.history_tokens.get(q.history_id, empty_token_bucket())
        r_tok = agg.query_retrieval_tokens.get(q.query_id, empty_token_bucket())
        h_info = histories_by_id.get(q.history_id)
        has_tagged = any(
            (q.query_id, k, st) in agg.query_cutoff_stage_tokens
            for k in cutoffs
            for st in ("answer", "judge")
        )
        for k in cutoffs:
            a_tok, j_tok = resolve_stage_tokens(agg, q.query_id, k, num_cutoffs, has_tagged)
            token_rows.append(
                _build_token_row(
                    q,
                    top_k=k,
                    shared_by=shared_by,
                    num_cutoffs=num_cutoffs,
                    buckets=(h_tok, r_tok, a_tok, j_tok),
                )
            )
            drow, ret_tel = build_duration_row(
                q,
                outcomes_by_key.get((q.query_id, k)),
                ctx={
                    "top_k": k,
                    "agg": agg,
                    "has_tagged": has_tagged,
                    "has_run_ret_tel": has_run_ret_tel,
                    "h_sec_raw": h_info.build_seconds if h_info is not None else None,
                    "hist_div": shared_by * num_cutoffs,
                    "shared_by": shared_by,
                },
            )
            if k == primary_cutoff:
                record_primary_duration_samples(col, q=q, h_info=h_info, drow=drow, ret_tel=ret_tel)
            duration_rows.append(drow)

    sec4, sec6 = build_section4_and_6(agg, token_rows)
    sec5 = assemble_latency_section(
        data,
        write_profile,
        col,
        {
            "llm_cache_total": agg.llm_cache_total,
            "succeeded_primary": int(overall_accuracy["succeeded_questions"]),
            "duration_rows": duration_rows,
        },
    )
    report: dict[str, Any] = {
        "schema_version": DAILY_REPORT_SCHEMA_VERSION,
        "report_kind": DAILY_REPORT_KIND,
        "generated_at": now_iso,
        "1_test_subject": _build_section1(data, questions_ordered, len(histories_by_id)),
        "2_config_group": _build_section2(data, cutoffs, primary_cutoff),
        "3_question_results_and_accuracy": sec3,
        "4_question_token_usage_by_stage": sec4,
        "5_question_duration_by_stage": sec5,
        "6_cache_hit_rate_stats": sec6,
    }
    if origin:
        report["1_test_subject"].update(
            {k: origin[k] for k in ("routine_plan", "trigger_source") if k in origin}
        )
    report["report_content_sha256"] = canonical_sha256(report)
    return report


__all__ = ["build_daily_report"]
