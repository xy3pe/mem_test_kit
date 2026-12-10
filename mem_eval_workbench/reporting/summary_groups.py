"""Per-selection-group matrix and question-diff builders for daily summaries."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from mem_eval_workbench.reporting.formatters import as_dict, is_strict_number, round_opt
from mem_eval_workbench.reporting.summary_loader import (
    LoadedSubjectReport,
    is_complete_acc,
    partition_latest_runs,
    pick_baseline_run,
    safe_rank,
    scores_equal,
)


def _build_overview_rows(
    runs: Sequence[LoadedSubjectReport],
    baseline: LoadedSubjectReport,
    selection_key: str,
    prev_scores: Mapping[tuple[str, str, str], float],
) -> list[dict[str, Any]]:
    base_acc = baseline.report["3_question_results_and_accuracy"]["overall_accuracy"]
    base_mean = base_acc.get("overall_mean_score_percent")
    base_complete = is_complete_acc(base_acc)
    rows: list[dict[str, Any]] = []
    for run in runs:
        s1 = run.report["1_test_subject"]
        s4 = run.report["4_question_token_usage_by_stage"]["totals_by_stage"]
        s6 = run.report["6_cache_hit_rate_stats"]
        acc = run.report["3_question_results_and_accuracy"]["overall_accuracy"]
        is_comp = is_complete_acc(acc)
        mean_pct = acc.get("overall_mean_score_percent")
        is_base = run.run_dir_rel == baseline.run_dir_rel
        if is_base:
            delta_base: float | None = 0.0
        else:
            both_comp = run.primary_cutoff == baseline.primary_cutoff and is_comp and base_complete
            both_num = is_strict_number(mean_pct) and is_strict_number(base_mean)
            delta_base = (
                round_opt(float(mean_pct) - float(base_mean), 2)
                if (both_comp and both_num)
                else None
            )
        prev_val = prev_scores.get((run.subject_id, run.config_group, selection_key))
        delta_prev = (
            round_opt(float(mean_pct) - float(prev_val), 2)
            if (is_comp and is_strict_number(mean_pct) and is_strict_number(prev_val))
            else None
        )
        all_llm, all_embed = as_dict(s4.get("all_llm")), as_dict(s4.get("all_embedding"))
        lc, ec = as_dict(s6.get("llm_cache")), as_dict(s6.get("embedding_cache"))
        rows.append(
            {
                "run_dir": run.run_dir_rel,
                "label": run.label,
                "is_baseline": is_base,
                "subject_id": run.subject_id,
                "subject_name": run.subject_name,
                "subject_type": run.subject_type,
                "config_group": run.config_group,
                "commit": str(s1.get("commit", ""))[:12],
                "primary_cutoff": run.primary_cutoff,
                "planned_questions": acc.get("planned_questions"),
                "succeeded_questions": acc.get("succeeded_questions"),
                "is_complete": is_comp,
                "overall_mean_score_percent": mean_pct,
                "delta_vs_baseline_percent": delta_base,
                "delta_vs_prev_percent": delta_prev,
                "binary_correct": acc.get("binary_correct"),
                "binary_total": acc.get("binary_total"),
                "binary_accuracy_percent": acc.get("binary_accuracy_percent"),
                "continuous_count": acc.get("continuous_count"),
                "continuous_mean_score": acc.get("continuous_mean_score"),
                "llm_total_tokens": all_llm.get("total_tokens"),
                "llm_logical_total_tokens": all_llm.get("logical_total_tokens"),
                "embedding_total_tokens": all_embed.get("total_tokens"),
                "total_wall_seconds": s1.get("total_wall_seconds"),
                "llm_cache_hit_rate_percent": lc.get("hit_rate_percent"),
                "embedding_cache_hit_rate_percent": ec.get("item_hit_rate_percent"),
                "report_json": run.report_json,
                "report_md": run.report_md,
                "report_html": run.report_html,
            }
        )
    return rows


def _build_dataset_matrix(
    runs: Sequence[LoadedSubjectReport], baseline: LoadedSubjectReport
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    ds_names: dict[str, str] = {}
    ds_metrics: dict[str, str] = {}
    scores: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for run in runs:
        acc = run.report["3_question_results_and_accuracy"]["overall_accuracy"]
        for ds in acc.get("by_dataset") or ():
            if not isinstance(ds, Mapping) or not ds.get("source_id"):
                continue
            src = str(ds["source_id"])
            ds_names[src] = str(ds.get("dataset_name") or src)
            if ds.get("metric_name") and src not in ds_metrics:
                ds_metrics[src] = str(ds["metric_name"])
            ds_mean = ds.get("mean_score")
            scores[src][run.label] = {
                "mean_score": ds_mean if is_strict_number(ds_mean) else None,
                "mean_score_percent": round_opt(
                    float(ds_mean) * 100.0 if is_strict_number(ds_mean) else None, 2
                ),
                "succeeded_questions": ds.get("succeeded_questions"),
                "planned_questions": ds.get("planned_questions"),
                "binary_correct": ds.get("binary_correct"),
                "binary_total": ds.get("binary_total"),
            }
    rows: list[dict[str, Any]] = []
    for src in sorted(ds_names):
        base_pct = scores[src].get(baseline.label, {}).get("mean_score_percent")
        per_sub = {}
        for run in runs:
            cell = dict(scores[src].get(run.label) or {})
            pct = cell.get("mean_score_percent")
            if run.run_dir_rel == baseline.run_dir_rel:
                cell["delta_vs_baseline_percent"] = 0.0
            else:
                both_comp = run.is_complete and baseline.is_complete
                both_num = is_strict_number(pct) and is_strict_number(base_pct)
                cell["delta_vs_baseline_percent"] = (
                    round_opt(float(pct) - float(base_pct), 2) if (both_comp and both_num) else None
                )
            per_sub[run.label] = cell
        rows.append(
            {
                "source_id": src,
                "dataset_name": ds_names[src],
                "metric_name": ds_metrics.get(src, ""),
                "per_subject": per_sub,
            }
        )
    return rows, ds_names


def _update_question_meta(
    q_meta: dict[tuple[str, str], dict[str, Any]],
    qkey: tuple[str, str],
    q: Mapping[str, Any],
    info: tuple[str, str, str, Mapping[str, str]],
) -> None:
    src, qid, fam, ds_names = info
    if qkey not in q_meta:
        q_text = str(q.get("question") or "").strip()
        one_line = q_text.replace("\n", " ")
        q_meta[qkey] = {
            "source_id": src,
            "dataset_name": str(q.get("dataset_name") or ds_names.get(src, src)),
            "query_id": qid,
            "canonical_family": fam,
            "question": q_text,
            "question_time": str(q.get("question_time") or ""),
            "reference_answers": [str(x) for x in (q.get("reference_answers") or ())],
            "rubric_items": [str(x) for x in (q.get("rubric_items") or ())],
            "gold_evidence": [],
            "question_preview": one_line[:120] + "…" if len(one_line) > 120 else one_line,
        }
    ev_check = as_dict(q.get("evidence_check"))
    if not q_meta[qkey]["gold_evidence"] and isinstance(ev_check.get("gold_items"), list):
        q_meta[qkey]["gold_evidence"] = [
            {
                "event_id": str(g.get("event_id") or ""),
                "session_id": str(g.get("session_id") or ""),
                "timestamp": str(g.get("timestamp") or ""),
                "text": str(g.get("text") or ""),
            }
            for g in ev_check["gold_items"]
            if isinstance(g, Mapping)
        ]


def _extract_question_cell(q: Mapping[str, Any], status: str, score: Any) -> dict[str, Any]:
    ev_check = as_dict(q.get("evidence_check"))
    diag = as_dict(q.get("diagnosis"))
    ev_hit = ""
    if ev_check.get("gold_total") and ev_check.get("retrieved_hits") is not None:
        rv = ev_check.get("first_gold_rank")
        ev_hit = (
            f"{ev_check['retrieved_hits']}/{ev_check['gold_total']} (#{rv})"
            if rv is not None
            else f"{ev_check['retrieved_hits']}/{ev_check['gold_total']}"
        )
    raw_ctxs = q.get("retrieved_contexts") if isinstance(q.get("retrieved_contexts"), list) else []
    picked_ctxs = [
        {
            "rank": safe_rank(c.get("rank"), fallback=idx_c),
            "is_gold": bool(c.get("is_gold")),
            "score": c.get("score"),
            "timestamp": str(c.get("timestamp") or ""),
            "content": str(c.get("content") or "")[:280],
        }
        for idx_c, c in enumerate(raw_ctxs, start=1)
        if isinstance(c, Mapping) and (idx_c <= 3 or c.get("is_gold"))
    ]
    return {
        "status": status,
        "score": round_opt(float(score), 4) if is_strict_number(score) else None,
        "passed": q.get("passed"),
        "result_label": str(q.get("result_label") or "—"),
        "actual_k": q.get("actual_k"),
        "diagnosis": {
            "code": str(diag.get("code") or ""),
            "label": str(diag.get("label") or ""),
            "reason": str(diag.get("reason") or ""),
        }
        if diag.get("code")
        else None,
        "evidence_hit": ev_hit,
        "model_answer": str(q.get("model_answer") or ""),
        "judge_rationale": str(q.get("judge_rationale") or ""),
        "error": str(q["error"]) if q.get("error") else None,
        "top_contexts": picked_ctxs,
    }


def _collect_family_and_question_outcomes(
    runs: Sequence[LoadedSubjectReport], ds_names: Mapping[str, str]
) -> tuple[
    list[dict[str, Any]],
    dict[tuple[str, str], dict[str, Any]],
    dict[tuple[str, str], dict[str, dict[str, Any]]],
]:
    fam_scores: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    fam_qids: dict[str, set[tuple[str, str]]] = defaultdict(set)
    q_meta: dict[tuple[str, str], dict[str, Any]] = {}
    q_outcomes: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for run in runs:
        for q in run.report["3_question_results_and_accuracy"].get("questions") or ():
            if not isinstance(q, Mapping):
                continue
            is_prim = q.get("is_primary_cutoff")
            if is_prim is not None:
                if not bool(is_prim):
                    continue
            elif q.get("top_k") != run.primary_cutoff:
                continue
            qid = str(q.get("query_id", ""))
            if not qid:
                continue
            src = str(q.get("source_id", ""))
            fam = str(q.get("canonical_family") or q.get("raw_family") or "unknown")
            qkey = (src, qid)
            fam_qids[fam].add(qkey)
            status = str(q.get("status", "unknown"))
            score = q.get("score")
            if status == "succeeded" and is_strict_number(score):
                fam_scores[fam][run.label].append(float(score))
            _update_question_meta(q_meta, qkey, q, (src, qid, fam, ds_names))
            q_outcomes[qkey][run.label] = _extract_question_cell(q, status, score)
    by_family = []
    for fam in sorted(fam_qids):
        per_sub = {}
        for run in runs:
            vals = fam_scores[fam].get(run.label, [])
            mean_v = (sum(vals) / len(vals)) if vals else None
            per_sub[run.label] = {
                "succeeded_count": len(vals),
                "mean_score": round_opt(mean_v, 4),
                "mean_score_percent": round_opt(mean_v * 100.0 if mean_v is not None else None, 2),
            }
        by_family.append(
            {"canonical_family": fam, "question_count": len(fam_qids[fam]), "per_subject": per_sub}
        )
    return by_family, q_meta, q_outcomes


def _build_stage_and_cache_rows(
    runs: Sequence[LoadedSubjectReport],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    stage_rows, cache_rows = [], []
    for run in runs:
        tot = as_dict(run.report["4_question_token_usage_by_stage"].get("totals_by_stage"))
        s5 = as_dict(run.report.get("5_question_duration_by_stage"))
        s5_sum = as_dict(s5.get("summary"))
        dur = as_dict(s5_sum.get("by_stage_seconds"))
        lp = as_dict(s5.get("latency_profile"))
        lw, lr, le = (
            as_dict(lp.get("write")),
            as_dict(lp.get("retrieval")),
            as_dict(lp.get("user_e2e")),
        )
        tok_fields = (
            "total_tokens",
            "logical_total_tokens",
            "embedding_tokens",
            "upstream_requests",
        )
        dur_stages = ("history_build", "retrieval", "answer", "user_e2e", "judge", "query_total")
        dur_fields = ("mean", "p50", "p90", "p95", "p99", "total")
        stage_rows.append(
            {
                "label": run.label,
                "tokens_by_stage": {
                    st: {k: as_dict(tot.get(st)).get(k, 0) for k in tok_fields}
                    for st in ("history_build", "retrieval", "answer", "judge")
                },
                "all_llm_total_tokens": as_dict(tot.get("all_llm")).get("total_tokens", 0),
                "all_llm_logical_tokens": as_dict(tot.get("all_llm")).get(
                    "logical_total_tokens", 0
                ),
                "all_embedding_tokens": as_dict(tot.get("all_embedding")).get("total_tokens", 0),
                "run_wall_seconds": s5_sum.get("run_wall_seconds"),
                "duration_by_stage_seconds": {
                    st: {k: as_dict(dur.get(st)).get(k) for k in dur_fields} for st in dur_stages
                },
                "latency_summary": {
                    "write_mode": lw.get("write_mode"),
                    "add_turn_p50_ms": as_dict(lw.get("add_ack_ms")).get("p50"),
                    "add_turn_p95_ms": as_dict(lw.get("add_ack_ms")).get("p95"),
                    "add_effective_turn_ms": lw.get("weighted_effective_turn_ms"),
                    "retrieval_p50_ms": as_dict(lr.get("net_ms")).get("p50"),
                    "retrieval_p95_ms": as_dict(lr.get("net_ms")).get("p95"),
                    "retrieval_local_p95_ms": as_dict(lr.get("local_engine_ms")).get("p95"),
                    "user_e2e_p50_s": as_dict(le.get("net_seconds")).get("p50"),
                    "user_e2e_p95_s": as_dict(le.get("net_seconds")).get("p95"),
                },
            }
        )
        s6 = run.report["6_cache_hit_rate_stats"]
        lc, ec = as_dict(s6.get("llm_cache")), as_dict(s6.get("embedding_cache"))
        cache_rows.append(
            {
                "label": run.label,
                "llm_lookups": lc.get("lookups", 0),
                "llm_hits": lc.get("hits", 0),
                "llm_hit_rate_percent": lc.get("hit_rate_percent"),
                "llm_upstream_requests": lc.get("upstream_requests", 0),
                "llm_saved_tokens": lc.get("saved_tokens", 0),
                "embed_item_lookups": ec.get("item_lookups", 0),
                "embed_item_hits": ec.get("item_hits", 0),
                "embed_item_hit_rate_percent": ec.get("item_hit_rate_percent"),
                "embed_batch_lookups": ec.get("batch_lookups", 0),
                "embed_fully_cached_batches": ec.get("fully_cached_batches", 0),
                "embed_batch_full_hit_rate_percent": ec.get("batch_full_hit_rate_percent"),
                "embed_saved_items": ec.get("saved_items", 0),
            }
        )
    return stage_rows, cache_rows


def _build_question_diffs(
    runs: Sequence[LoadedSubjectReport],
    baseline: LoadedSubjectReport,
    q_meta: Mapping[tuple[str, str], Mapping[str, Any]],
    q_outcomes: Mapping[tuple[str, str], Mapping[str, dict[str, Any]]],
) -> dict[str, Any]:
    diff_rows: list[dict[str, Any]] = []
    cat_counts: Counter[str] = Counter()
    all_agree = 0
    for qkey in sorted(q_meta):
        per_sub = {
            r.label: q_outcomes[qkey].get(
                r.label,
                {
                    "status": "missing",
                    "score": None,
                    "passed": None,
                    "result_label": "未覆盖",
                    "actual_k": None,
                },
            )
            for r in runs
        }
        if len(runs) < 2 or all(
            per_sub[r.label]["status"] == per_sub[runs[0].label]["status"]
            and scores_equal(per_sub[r.label]["score"], per_sub[runs[0].label]["score"])
            for r in runs[1:]
        ):
            all_agree += 1
            continue
        base_cell = per_sub[baseline.label]
        base_s = (
            float(base_cell["score"])
            if (base_cell["status"] == "succeeded" and base_cell["score"] is not None)
            else None
        )
        other_s: list[float] = []
        for r in runs:
            if r.run_dir_rel == baseline.run_dir_rel:
                continue
            cell = per_sub[r.label]
            if cell["status"] == "succeeded" and cell["score"] is not None:
                other_s.append(float(cell["score"]))
        all_s = [
            float(c["score"])
            for c in per_sub.values()
            if c["status"] == "succeeded" and c["score"] is not None
        ]
        max_s, min_s = (max(all_s), min(all_s)) if all_s else (None, None)
        other_better = bool(other_s and (base_s is None or any(s > base_s + 1e-6 for s in other_s)))
        base_better = bool(
            base_s is not None
            and any(
                per_sub[r.label]["status"] != "succeeded"
                or per_sub[r.label]["score"] is None
                or base_s > float(per_sub[r.label]["score"]) + 1e-6
                for r in runs
                if r.run_dir_rel != baseline.run_dir_rel
            )
        )
        cat = "baseline_loss" if other_better else ("baseline_win" if base_better else "other_diff")
        cat_counts[cat] += 1
        diff_rows.append(
            {
                **q_meta[qkey],
                "category": cat,
                "baseline_score": round_opt(base_s, 4),
                "max_score": round_opt(max_s, 4),
                "min_score": round_opt(min_s, 4),
                "spread": round_opt(max_s - min_s, 4)
                if (max_s is not None and min_s is not None)
                else None,
                "per_subject": per_sub,
            }
        )
    cat_order = {"baseline_loss": 0, "other_diff": 1, "baseline_win": 2}
    diff_rows.sort(
        key=lambda row: (
            cat_order.get(row["category"], 9),
            -(row["spread"] if row["spread"] is not None else -1.0),
            row["source_id"],
            row["query_id"],
        )
    )
    return {
        "baseline_label": baseline.label,
        "total_questions": len(q_meta),
        "all_agree_count": all_agree,
        "diff_count": len(diff_rows),
        "baseline_loss_count": cat_counts["baseline_loss"],
        "baseline_win_count": cat_counts["baseline_win"],
        "other_diff_count": cat_counts["other_diff"],
        "questions": diff_rows,
    }


def build_selection_group(
    selection_key: str,
    runs: Sequence[LoadedSubjectReport],
    prev_scores: Mapping[tuple[str, str, str], float],
    *,
    include_all_runs: bool = False,
    first_is_baseline: bool = False,
) -> dict[str, Any]:
    """Assemble all 5 comparison sections for one selection group."""
    active_runs, historical_runs = partition_latest_runs(runs, include_all_runs=include_all_runs)
    baseline = active_runs[0] if first_is_baseline else pick_baseline_run(active_runs)
    overview_rows = _build_overview_rows(active_runs, baseline, selection_key, prev_scores)
    by_dataset, ds_names = _build_dataset_matrix(active_runs, baseline)
    by_family, q_meta, q_outcomes = _collect_family_and_question_outcomes(active_runs, ds_names)
    stage_rows, cache_rows = _build_stage_and_cache_rows(active_runs)
    diffs = _build_question_diffs(active_runs, baseline, q_meta, q_outcomes)
    return {
        "selection_key": selection_key,
        "selection_digests": sorted(
            {r.selection_digest for r in active_runs if r.selection_digest}
        ),
        "subject_count": len(active_runs),
        "subject_labels": [r.label for r in active_runs],
        "baseline_label": baseline.label,
        "1_overview": overview_rows,
        "2_accuracy_matrix": {"by_dataset": by_dataset, "by_family": by_family},
        "3_stage_cost_and_duration": stage_rows,
        "4_cache_comparison": cache_rows,
        "5_question_diffs": diffs,
        "historical_runs": historical_runs,
    }
