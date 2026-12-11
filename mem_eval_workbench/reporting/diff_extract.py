"""Report extraction, cutoff selection, and config-diff helpers for paired run diffs."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.metrics.failure_diagnosis import failure_label
from mem_eval_workbench.reporting.formatters import is_finite_number
from mem_eval_workbench.reporting.migrations import (
    normalize_daily_report,
    validate_daily_report_sections,
)

REPORT_JSON_NAME = "daily_eval_report.json"


def opt_delta(a: Any, b: Any, digits: int = 2) -> float | None:
    """Compute rounded ``b - a`` when both inputs are finite numbers."""
    if is_finite_number(a) and is_finite_number(b):
        return round(float(b) - float(a), digits)
    return None


def parse_optional_int(value: Any) -> int | None:
    """Parse an integer cutoff or count, rejecting booleans and non-integral floats."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def resolve_report_path(path_like: str | Path) -> Path:
    """Resolve a run directory or report JSON path to ``daily_eval_report.json``."""
    path = Path(path_like).resolve()
    if path.is_file():
        return path
    candidate = path / REPORT_JSON_NAME
    if candidate.is_file():
        return candidate
    raise FileNotFoundError(f"Cannot find {REPORT_JSON_NAME} under {path} (generate report first)")


def load_report_doc(path_like: str | Path) -> tuple[Path, dict[str, Any]]:
    """Load, validate, and schema-normalize a daily evaluation report JSON."""
    json_path = resolve_report_path(path_like)
    try:
        raw = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Unreadable report JSON {json_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {json_path}")
    validate_daily_report_sections(raw, source=json_path)
    return json_path, normalize_daily_report(raw)


def extract_run_meta(json_path: Path, doc: Mapping[str, Any]) -> dict[str, Any]:
    """Extract compact run-level metadata from a normalized daily report."""
    s1 = doc["1_test_subject"]
    s2 = doc["2_config_group"]
    s3 = doc["3_question_results_and_accuracy"]
    acc = s3.get("overall_accuracy") or {}
    tot = doc["4_question_token_usage_by_stage"].get("totals_by_stage") or {}
    all_llm = tot.get("all_llm") if isinstance(tot.get("all_llm"), Mapping) else {}
    all_emb = tot.get("all_embedding") if isinstance(tot.get("all_embedding"), Mapping) else {}
    s6 = doc["6_cache_hit_rate_stats"]
    lc = s6.get("llm_cache") if isinstance(s6.get("llm_cache"), Mapping) else {}
    ec = s6.get("embedding_cache") if isinstance(s6.get("embedding_cache"), Mapping) else {}
    sel = s1.get("selection") if isinstance(s1.get("selection"), Mapping) else {}
    planned, succeeded = acc.get("planned_questions"), acc.get("succeeded_questions")
    is_complete = (
        isinstance(planned, int)
        and isinstance(succeeded, int)
        and not isinstance(planned, bool)
        and not isinstance(succeeded, bool)
        and planned > 0
        and succeeded == planned
    )
    subj_name = str(s1.get("subject_name") or s1.get("subject_id") or "")
    cfg_group = str(s2.get("config_group") or "")
    return {
        "run_dir": str(json_path.parent),
        "report_json": str(json_path),
        "subject_id": str(s1.get("subject_id") or ""),
        "subject_name": subj_name,
        "subject_type": str(s1.get("subject_type") or ""),
        "config_group": cfg_group,
        "label": f"{subj_name} ({cfg_group or 'default'})",
        "commit": str(s1.get("commit") or "")[:12],
        "run_id": str(s1.get("run_id") or ""),
        "run_date": str(s1.get("run_date") or "")[:10],
        "completion_reason": str(s1.get("completion_reason") or "completed"),
        "is_replay": bool(s1.get("is_replay", False)),
        "selection_key": str(sel.get("selection_key") or ""),
        "primary_cutoff": int(s3.get("primary_cutoff") or s2.get("primary_cutoff") or 50),
        "planned_questions": planned,
        "succeeded_questions": succeeded,
        "is_complete": is_complete,
        "overall_mean_score_percent": acc.get("overall_mean_score_percent"),
        "binary_accuracy_percent": acc.get("binary_accuracy_percent"),
        "total_wall_seconds": s1.get("total_wall_seconds"),
        "llm_total_tokens": all_llm.get("total_tokens"),
        "llm_logical_tokens": all_llm.get("logical_total_tokens"),
        "embedding_total_tokens": all_emb.get("total_tokens"),
        "llm_cache_hit_rate_percent": lc.get("hit_rate_percent"),
        "embedding_cache_hit_rate_percent": ec.get("item_hit_rate_percent"),
    }


def _semantic_config_snapshot(doc: Mapping[str, Any]) -> dict[str, Any]:
    s2 = doc.get("2_config_group") if isinstance(doc.get("2_config_group"), Mapping) else {}
    llm = s2.get("llm") if isinstance(s2.get("llm"), Mapping) else {}
    qa_llm = s2.get("qa_llm") if isinstance(s2.get("qa_llm"), Mapping) else {}
    judge_llm = s2.get("judge_llm") if isinstance(s2.get("judge_llm"), Mapping) else {}
    emb = s2.get("embedding") if isinstance(s2.get("embedding"), Mapping) else {}
    pm = s2.get("profile_metadata") if isinstance(s2.get("profile_metadata"), Mapping) else {}
    raw_sp = s2.get("system_params") if isinstance(s2.get("system_params"), Mapping) else {}
    skip = {
        "sdk_profile_digest",
        "sdk_profile_file",
        "canonical_config_fingerprint",
        "schema_sha256",
    }
    llm_model = str(llm.get("model") or "")
    return {
        "config_group": str(s2.get("config_group") or ""),
        "primary_cutoff": s2.get("primary_cutoff"),
        "llm_model": llm_model,
        "qa_model": str(qa_llm.get("model") or pm.get("qa_model") or llm_model),
        "judge_model": str(judge_llm.get("model") or pm.get("judge_model") or llm_model),
        "embedding_model": str(emb.get("model") or ""),
        "embedding_dim": emb.get("dimensions"),
        "system_params": {k: v for k, v in raw_sp.items() if k not in skip},
    }


def _flatten_cfg(obj: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(obj, Mapping):
        if not obj:
            return {prefix: {}} if prefix else {}
        out: dict[str, Any] = {}
        for key in sorted(obj.keys(), key=str):
            kp = f"{prefix}.{key}" if prefix else str(key)
            out.update(_flatten_cfg(obj[key], kp))
        return out
    return {prefix: obj}


def build_report_config_diff(
    base_doc: Mapping[str, Any], head_doc: Mapping[str, Any]
) -> dict[str, Any]:
    """Compare semantic configuration and judge identity across two reports."""
    snap_a, snap_b = _semantic_config_snapshot(base_doc), _semantic_config_snapshot(head_doc)
    flat_a, flat_b = _flatten_cfg(snap_a), _flatten_cfg(snap_b)
    changes: list[dict[str, Any]] = []
    for key in sorted(set(flat_a) | set(flat_b)):
        in_a, in_b = key in flat_a, key in flat_b
        va, vb = flat_a.get(key), flat_b.get(key)
        if in_a and not in_b:
            changes.append({"path": key, "kind": "removed", "base": va, "head": None})
        elif not in_a and in_b:
            changes.append({"path": key, "kind": "added", "base": None, "head": vb})
        elif va != vb:
            changes.append({"path": key, "kind": "changed", "base": va, "head": vb})
    s2_a, s2_b = base_doc.get("2_config_group") or {}, head_doc.get("2_config_group") or {}
    pm_a, pm_b = s2_a.get("profile_metadata") or {}, s2_b.get("profile_metadata") or {}
    fp_a, fp_b = pm_a.get("judge_model_fingerprint"), pm_b.get("judge_model_fingerprint")
    judge_changed = bool(
        snap_a["judge_model"] != snap_b["judge_model"] or (fp_a and fp_b and fp_a != fp_b)
    )
    base_fp = str(pm_a.get("config_fingerprint") or s2_a.get("method_fingerprint") or "")
    head_fp = str(pm_b.get("config_fingerprint") or s2_b.get("method_fingerprint") or "")
    return {
        "same": not changes,
        "change_count": len(changes),
        "judge_changed": judge_changed,
        "base_judge_model": snap_a["judge_model"],
        "head_judge_model": snap_b["judge_model"],
        "base_config_fingerprint": base_fp,
        "head_config_fingerprint": head_fp,
        "changes": changes,
    }


def select_questions_by_cutoff(
    doc: Mapping[str, Any], *, cutoff: int | None
) -> tuple[int, dict[tuple[str, str], dict[str, Any]]]:
    """Select per-question rows for an explicit or primary cutoff."""
    s2, s3 = doc["2_config_group"], doc["3_question_results_and_accuracy"]
    chosen_k = (
        parse_optional_int(cutoff)
        if cutoff is not None
        else (
            parse_optional_int(s3.get("primary_cutoff"))
            or parse_optional_int(s2.get("primary_cutoff"))
            or 50
        )
    )
    if chosen_k is None or chosen_k <= 0:
        raise ValueError(f"Invalid cutoff value: {cutoff!r}")
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in s3.get("questions") or ():
        if not isinstance(row, Mapping):
            continue
        q_k = parse_optional_int(row.get("top_k"))
        if cutoff is not None:
            if q_k != chosen_k:
                continue
        else:
            is_primary = row.get("is_primary_cutoff")
            if is_primary is not None and not bool(is_primary):
                continue
            if is_primary is None and q_k is not None and q_k != chosen_k:
                continue
        qid = str(row.get("query_id") or "")
        if qid:
            out[(str(row.get("source_id") or ""), qid)] = dict(row)
    return chosen_k, out


def select_duration_rows_by_cutoff(
    doc: Mapping[str, Any], *, cutoff: int
) -> dict[tuple[str, str], dict[str, Any]]:
    """Select Section 5 duration rows matching ``cutoff``."""
    s5 = doc.get("5_question_duration_by_stage")
    if not isinstance(s5, Mapping):
        return {}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in s5.get("questions") or ():
        if not isinstance(row, Mapping):
            continue
        q_k = parse_optional_int(row.get("top_k"))
        if q_k is not None and q_k != cutoff:
            continue
        qid = str(row.get("query_id") or "")
        if qid:
            out[(str(row.get("source_id") or ""), qid)] = dict(row)
    return out


def extract_row_retrieval_ms(
    row: Mapping[str, Any] | None,
) -> tuple[float | None, float | None, str]:
    """Return ``(retrieval_net_ms, retrieval_local_ms, cache_state)`` from a duration row."""
    if not isinstance(row, Mapping):
        return None, None, "unknown"
    net_ms = row.get("retrieval_net_ms")
    if not is_finite_number(net_ms):
        net_ms = row.get("retrieval_ms")
    if not is_finite_number(net_ms):
        stages = row.get("stages_seconds") if isinstance(row.get("stages_seconds"), Mapping) else {}
        if is_finite_number(stages.get("retrieval")):
            net_ms = float(stages["retrieval"]) * 1000.0
    local_ms = row.get("retrieval_local_ms")
    state = str(row.get("retrieval_cache_state") or "unknown")
    return (
        float(net_ms) if is_finite_number(net_ms) else None,
        float(local_ms) if is_finite_number(local_ms) else None,
        state,
    )


def extract_row_user_e2e_s(row: Mapping[str, Any] | None) -> float | None:
    """Return user end-to-end latency in seconds from a duration row."""
    if not isinstance(row, Mapping):
        return None
    val = row.get("user_e2e_net_seconds")
    if not is_finite_number(val):
        val = row.get("user_e2e_seconds")
    if not is_finite_number(val):
        stages = row.get("stages_seconds") if isinstance(row.get("stages_seconds"), Mapping) else {}
        if is_finite_number(stages.get("retrieval")) and is_finite_number(stages.get("answer")):
            val = float(stages["retrieval"]) + float(stages["answer"])
    return float(val) if is_finite_number(val) else None


def _evidence_hit_text(row: Mapping[str, Any]) -> str:
    ev = row.get("evidence_check")
    if not isinstance(ev, Mapping):
        return "—"
    total, hits, rank = ev.get("gold_total"), ev.get("retrieved_hits"), ev.get("first_gold_rank")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        return "无金标"
    hit_n = hits if isinstance(hits, int) and not isinstance(hits, bool) else 0
    hit_s = f"{hit_n}/{total}"
    return f"{hit_s} (#{rank})" if rank is not None and not isinstance(rank, bool) else hit_s


def _extract_retrieved_preview(row: Mapping[str, Any], limit: int = 3) -> list[str]:
    for key in ("retrieved_memories", "retrieved_snippets", "retrieved_contexts", "top_memories"):
        raw = row.get(key)
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            continue
        snippets: list[str] = []
        for item in raw[:limit]:
            text = (
                str(item.get("content") or item.get("text") or item.get("summary") or "").strip()
                if isinstance(item, Mapping)
                else str(item or "").strip()
            )
            if text:
                snippets.append(text[:220] + ("…" if len(text) > 220 else ""))
        if snippets:
            return snippets
    return []


def question_side_summary(
    row: Mapping[str, Any] | None,
    dur_row: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize one side (Base or Head) of a question for paired comparison."""
    if row is None:
        return {
            "status": "missing",
            "score": None,
            "passed": None,
            "result_label": "未完成(missing)",
            "diag_code": "runtime_error",
            "diag_label": failure_label("runtime_error"),
            "diag_reason": "本轮缺少该题记录",
            "model_answer": "",
            "evidence_hit": "—",
            "retrieved_preview": [],
            "retrieval_ms": None,
            "user_e2e_seconds": None,
            "error": "missing",
        }
    diag = row.get("diagnosis") if isinstance(row.get("diagnosis"), Mapping) else {}
    code = str(diag.get("code") or ("passed" if row.get("passed") is True else ""))
    ret_ms, _loc_ms, _st = extract_row_retrieval_ms(dur_row)
    e2e_s = extract_row_user_e2e_s(dur_row)
    return {
        "status": str(row.get("status") or "unknown"),
        "score": float(row["score"]) if is_finite_number(row.get("score")) else None,
        "passed": row.get("passed") if isinstance(row.get("passed"), bool) else None,
        "result_label": str(row.get("result_label") or "—"),
        "diag_code": code or "unknown",
        "diag_label": str(diag.get("label") or (failure_label(code) if code else "—")),
        "diag_reason": str(diag.get("reason") or ""),
        "model_answer": str(row.get("model_answer") or ""),
        "evidence_hit": _evidence_hit_text(row),
        "retrieved_preview": _extract_retrieved_preview(row),
        "retrieval_ms": round(ret_ms, 1) if ret_ms is not None else None,
        "user_e2e_seconds": round(e2e_s, 2) if e2e_s is not None else None,
        "error": str(row.get("error") or "") or None,
    }
