"""Paired two-run diff, root-cause migration analysis, regression gate, and HTML/MD/JSON reporting.

Compares any two evaluation runs (agent_memory or competitor, complete or time-boxed) strictly on
their paired intersection of succeeded questions so 8h time-boxed runs remain apples-to-apples comparable.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote
from zoneinfo import ZoneInfo

from failure_diagnosis import failure_label, failure_tone
from latency_stats import (
    DEFAULT_LATENCY_GATE_MIN_SAMPLES,
    compute_distribution,
    compute_relative_increase_pct,
    evaluate_latency_gate,
)
from report_theme import (
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_delta_bar_html,
    render_score_bar_html,
    render_stacked_bar_html,
    DATASET_LABELS,
    TASK_FAMILY_LABELS as FAMILY_LABELS,
    render_topbar_html,
)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
REPORT_JSON_NAME = "daily_eval_report.json"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(raw_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _round_opt(value: float | None, digits: int = 2) -> float | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(float(value), digits)


def _fmt_pct(value: Any, *, signed: bool = False) -> str:
    if not _is_finite_number(value):
        return "—"
    v = float(value)
    prefix = "+" if signed and v > 0 else ""
    return f"{prefix}{v:.2f}%"


def _fmt_num(value: Any, *, digits: int = 0) -> str:
    if not _is_finite_number(value):
        return "—"
    v = float(value)
    if digits == 0:
        return f"{int(round(v)):,}"
    return f"{v:,.{digits}f}"


def _resolve_report_path(path_like: str | Path) -> Path:
    p = Path(path_like).resolve()
    if p.is_file():
        return p
    candidate = p / REPORT_JSON_NAME
    if candidate.is_file():
        return candidate
    raise FileNotFoundError(
        f"Cannot find {REPORT_JSON_NAME} under {p} (generate report first via daily.sh report)"
    )


def _load_report_doc(path_like: str | Path) -> tuple[Path, dict[str, Any]]:
    json_path = _resolve_report_path(path_like)
    try:
        doc = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Unreadable report JSON {json_path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"Expected JSON object in {json_path}")
    for section in (
        "1_test_subject",
        "2_config_group",
        "3_question_results_and_accuracy",
        "4_question_token_usage_by_stage",
        "6_cache_hit_rate_stats",
    ):
        if not isinstance(doc.get(section), dict):
            raise ValueError(f"Missing section {section!r} in {json_path}")
    return json_path, doc


def _extract_run_meta(json_path: Path, doc: Mapping[str, Any]) -> dict[str, Any]:
    s1 = doc["1_test_subject"]
    s2 = doc["2_config_group"]
    s3 = doc["3_question_results_and_accuracy"]
    acc = s3.get("overall_accuracy") or {}
    s4 = doc["4_question_token_usage_by_stage"]
    tot = s4.get("totals_by_stage") or {}
    all_llm = tot.get("all_llm") if isinstance(tot.get("all_llm"), Mapping) else {}
    all_emb = (
        tot.get("all_embedding")
        if isinstance(tot.get("all_embedding"), Mapping)
        else {}
    )
    s6 = doc["6_cache_hit_rate_stats"]
    lc = s6.get("llm_cache") if isinstance(s6.get("llm_cache"), Mapping) else {}
    ec = (
        s6.get("embedding_cache")
        if isinstance(s6.get("embedding_cache"), Mapping)
        else {}
    )
    sel = s1.get("selection") if isinstance(s1.get("selection"), Mapping) else {}
    planned = acc.get("planned_questions")
    succeeded = acc.get("succeeded_questions")
    is_complete = (
        isinstance(planned, int)
        and isinstance(succeeded, int)
        and not isinstance(planned, bool)
        and not isinstance(succeeded, bool)
        and planned > 0
        and succeeded == planned
    )
    return {
        "run_dir": str(json_path.parent),
        "report_json": str(json_path),
        "subject_id": str(s1.get("subject_id") or ""),
        "subject_name": str(s1.get("subject_name") or s1.get("subject_id") or ""),
        "subject_type": str(s1.get("subject_type") or ""),
        "config_group": str(s2.get("config_group") or ""),
        "label": f"{s1.get('subject_name') or s1.get('subject_id')} ({s2.get('config_group') or 'default'})",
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


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item) for item in value]
    return value


def _md_cell(value: Any) -> str:
    return str(value if value is not None else "—").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _parse_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _semantic_config_snapshot(doc: Mapping[str, Any]) -> dict[str, Any]:
    s2 = doc.get("2_config_group") if isinstance(doc.get("2_config_group"), Mapping) else {}
    llm = s2.get("llm") if isinstance(s2.get("llm"), Mapping) else {}
    qa_llm = s2.get("qa_llm") if isinstance(s2.get("qa_llm"), Mapping) else {}
    judge_llm = s2.get("judge_llm") if isinstance(s2.get("judge_llm"), Mapping) else {}
    emb = s2.get("embedding") if isinstance(s2.get("embedding"), Mapping) else {}
    pm = s2.get("profile_metadata") if isinstance(s2.get("profile_metadata"), Mapping) else {}
    raw_sp = s2.get("system_params") if isinstance(s2.get("system_params"), Mapping) else {}
    clean_sp = {
        k: v
        for k, v in raw_sp.items()
        if k not in {"sdk_profile_digest", "sdk_profile_file", "canonical_config_fingerprint", "schema_sha256"}
    }
    return {
        "config_group": str(s2.get("config_group") or ""),
        "primary_cutoff": s2.get("primary_cutoff"),
        "llm_model": str(llm.get("model") or ""),
        "qa_model": str(qa_llm.get("model") or pm.get("qa_model") or llm.get("model") or ""),
        "judge_model": str(judge_llm.get("model") or pm.get("judge_model") or llm.get("model") or ""),
        "embedding_model": str(emb.get("model") or ""),
        "embedding_dim": emb.get("dimensions"),
        "system_params": clean_sp,
    }


def _flatten_cfg(obj: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(obj, Mapping):
        if not obj:
            return {prefix: {}} if prefix else {}
        out: dict[str, Any] = {}
        for k in sorted(obj.keys(), key=str):
            kp = f"{prefix}.{k}" if prefix else str(k)
            out.update(_flatten_cfg(obj[k], kp))
        return out
    return {prefix: obj}


def _build_report_config_diff(
    base_doc: Mapping[str, Any], head_doc: Mapping[str, Any]
) -> dict[str, Any]:
    snap_a = _semantic_config_snapshot(base_doc)
    snap_b = _semantic_config_snapshot(head_doc)
    flat_a = _flatten_cfg(snap_a)
    flat_b = _flatten_cfg(snap_b)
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
    pm_a = (base_doc.get("2_config_group") or {}).get("profile_metadata") or {}
    pm_b = (head_doc.get("2_config_group") or {}).get("profile_metadata") or {}
    judge_changed = bool(
        snap_a["judge_model"] != snap_b["judge_model"]
        or (
            pm_a.get("judge_model_fingerprint")
            and pm_b.get("judge_model_fingerprint")
            and pm_a.get("judge_model_fingerprint") != pm_b.get("judge_model_fingerprint")
        )
    )
    return {
        "same": len(changes) == 0,
        "change_count": len(changes),
        "judge_changed": judge_changed,
        "base_judge_model": snap_a["judge_model"],
        "head_judge_model": snap_b["judge_model"],
        "base_config_fingerprint": str(pm_a.get("config_fingerprint") or (base_doc.get("2_config_group") or {}).get("method_fingerprint") or ""),
        "head_config_fingerprint": str(pm_b.get("config_fingerprint") or (head_doc.get("2_config_group") or {}).get("method_fingerprint") or ""),
        "changes": changes,
    }


def _select_questions_by_cutoff(
    doc: Mapping[str, Any], *, cutoff: int | None
) -> tuple[int, dict[tuple[str, str], dict[str, Any]]]:
    s2 = doc["2_config_group"]
    s3 = doc["3_question_results_and_accuracy"]
    chosen_k = (
        _parse_optional_int(cutoff)
        if cutoff is not None
        else (
            _parse_optional_int(s3.get("primary_cutoff"))
            or _parse_optional_int(s2.get("primary_cutoff"))
            or 50
        )
    )
    if chosen_k is None or chosen_k <= 0:
        raise ValueError(f"Invalid cutoff value: {cutoff!r}")
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for q in s3.get("questions") or ():
        if not isinstance(q, Mapping):
            continue
        raw_k = q.get("top_k") if q.get("top_k") is not None else q.get("cutoff")
        q_k = _parse_optional_int(raw_k)
        if cutoff is not None:
            if q_k != chosen_k:
                continue
        else:
            is_primary = q.get("is_primary_cutoff")
            if is_primary is not None:
                if not bool(is_primary):
                    continue
            elif q_k is not None and q_k != chosen_k:
                continue
        src = str(q.get("source_id") or "")
        qid = str(q.get("query_id") or "")
        if not qid:
            continue
        out[(src, qid)] = dict(q)
    return chosen_k, out


def _evidence_hit_text(q: Mapping[str, Any]) -> str:
    ev = q.get("evidence_check")
    if not isinstance(ev, Mapping):
        return "—"
    total = ev.get("gold_total")
    hits = ev.get("retrieved_hits")
    rank = ev.get("first_gold_rank")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        return "无金标"
    hit_s = f"{hits if isinstance(hits, int) and not isinstance(hits, bool) else 0}/{total}"
    return f"{hit_s} (#{rank})" if rank is not None and not isinstance(rank, bool) else hit_s


def _extract_retrieved_preview(q: Mapping[str, Any], limit: int = 3) -> list[str]:
    snippets: list[str] = []
    for key in ("retrieved_memories", "retrieved_snippets", "retrieved_contexts", "top_memories"):
        raw = q.get(key)
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            continue
        for item in raw[:limit]:
            if isinstance(item, Mapping):
                txt = str(item.get("content") or item.get("text") or item.get("summary") or "").strip()
            else:
                txt = str(item or "").strip()
            if txt:
                snippets.append(txt[:220] + ("…" if len(txt) > 220 else ""))
        if snippets:
            break
    return snippets


def _question_side_summary(
    q: Mapping[str, Any] | None,
    dur_row: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if q is None:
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
    diag = q.get("diagnosis") if isinstance(q.get("diagnosis"), Mapping) else {}
    code = str(diag.get("code") or ("passed" if q.get("passed") is True else ""))
    label = str(diag.get("label") or (failure_label(code) if code else "—"))
    ret_ms, _loc_ms, _st = _extract_row_retrieval_ms(dur_row)
    e2e_s = None
    if isinstance(dur_row, Mapping):
        for ek in ("user_e2e_net_seconds", "user_e2e_seconds"):
            if _is_finite_number(dur_row.get(ek)):
                e2e_s = round(float(dur_row[ek]), 2)
                break
    return {
        "status": str(q.get("status") or "unknown"),
        "score": float(q["score"]) if _is_finite_number(q.get("score")) else None,
        "passed": q.get("passed") if isinstance(q.get("passed"), bool) else None,
        "result_label": str(q.get("result_label") or "—"),
        "diag_code": code or "unknown",
        "diag_label": label,
        "diag_reason": str(diag.get("reason") or ""),
        "model_answer": str(q.get("model_answer") or ""),
        "evidence_hit": _evidence_hit_text(q),
        "retrieved_preview": _extract_retrieved_preview(q),
        "retrieval_ms": round(ret_ms, 1) if ret_ms is not None else None,
        "user_e2e_seconds": e2e_s,
        "error": str(q.get("error") or "") or None,
    }


def _select_duration_rows_by_cutoff(
    doc: Mapping[str, Any], *, cutoff: int
) -> dict[tuple[str, str], dict[str, Any]]:
    s5 = doc.get("5_question_duration_by_stage")
    if not isinstance(s5, Mapping):
        return {}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in s5.get("questions") or ():
        if not isinstance(row, Mapping):
            continue
        raw_k = row.get("top_k") if row.get("top_k") is not None else row.get("cutoff")
        q_k = _parse_optional_int(raw_k)
        if q_k is not None and q_k != cutoff:
            continue
        src = str(row.get("source_id") or "")
        qid = str(row.get("query_id") or "")
        if qid:
            out[(src, qid)] = dict(row)
    return out


def _extract_row_retrieval_ms(row: Mapping[str, Any] | None) -> tuple[float | None, float | None, str]:
    """Return (retrieval_net_ms, retrieval_local_ms, cache_state) from a Section 5 row."""
    if not isinstance(row, Mapping):
        return None, None, "unknown"
    net_ms = row.get("retrieval_net_ms")
    if not _is_finite_number(net_ms):
        net_ms = row.get("retrieval_ms")
    if not _is_finite_number(net_ms):
        st = row.get("stages_seconds") if isinstance(row.get("stages_seconds"), Mapping) else {}
        if _is_finite_number(st.get("retrieval")):
            net_ms = float(st["retrieval"]) * 1000.0
    local_ms = row.get("retrieval_local_ms")
    state = str(row.get("retrieval_cache_state") or "unknown")
    return (
        float(net_ms) if _is_finite_number(net_ms) else None,
        float(local_ms) if _is_finite_number(local_ms) else None,
        state,
    )


def _extract_row_user_e2e_s(row: Mapping[str, Any] | None) -> float | None:
    if not isinstance(row, Mapping):
        return None
    val = row.get("user_e2e_net_seconds")
    if not _is_finite_number(val):
        val = row.get("user_e2e_seconds")
    if not _is_finite_number(val):
        st = row.get("stages_seconds") if isinstance(row.get("stages_seconds"), Mapping) else {}
        if _is_finite_number(st.get("retrieval")) and _is_finite_number(st.get("answer")):
            val = float(st["retrieval"]) + float(st["answer"])
    return float(val) if _is_finite_number(val) else None


def diff_runs(
    base_run: str | Path,
    head_run: str | Path,
    *,
    cutoff: int | None = None,
    max_score_drop_pct: float | None = 2.0,
    max_regressed_count: int | None = None,
    max_root_cause_spike: int | None = None,
    max_retrieval_p95_increase_pct: float | None = None,
    max_add_turn_p95_increase_pct: float | None = None,
) -> dict[str, Any]:
    """Build a strict paired intersection diff + regression gate between two runs."""
    if max_score_drop_pct is not None:
        if not _is_finite_number(max_score_drop_pct) or float(max_score_drop_pct) < 0:
            raise ValueError(
                f"max_score_drop_pct must be a finite non-negative number, got {max_score_drop_pct!r}"
            )
    if max_regressed_count is not None:
        if isinstance(max_regressed_count, bool) or not isinstance(max_regressed_count, int) or max_regressed_count < 0:
            raise ValueError(
                f"max_regressed_count must be a non-negative integer, got {max_regressed_count!r}"
            )
    if max_root_cause_spike is not None:
        if isinstance(max_root_cause_spike, bool) or not isinstance(max_root_cause_spike, int) or max_root_cause_spike < 0:
            raise ValueError(
                f"max_root_cause_spike must be a non-negative integer, got {max_root_cause_spike!r}"
            )
    for opt_name, opt_val in (
        ("max_retrieval_p95_increase_pct", max_retrieval_p95_increase_pct),
        ("max_add_turn_p95_increase_pct", max_add_turn_p95_increase_pct),
    ):
        if opt_val is not None:
            if not _is_finite_number(opt_val) or float(opt_val) < 0:
                raise ValueError(
                    f"{opt_name} must be a finite non-negative number, got {opt_val!r}"
                )
    base_path, base_doc = _load_report_doc(base_run)
    head_path, head_doc = _load_report_doc(head_run)
    base_meta = _extract_run_meta(base_path, base_doc)
    head_meta = _extract_run_meta(head_path, head_doc)

    base_k, base_qs = _select_questions_by_cutoff(base_doc, cutoff=cutoff)
    head_k, head_qs = _select_questions_by_cutoff(head_doc, cutoff=cutoff)
    if base_k != head_k:
        raise ValueError(
            f"Cutoff mismatch between base (Top {base_k}) and head (Top {head_k}); "
            "pass --cutoff explicitly to compare at a common retrieval depth"
        )
    all_keys = sorted(set(base_qs.keys()) | set(head_qs.keys()))
    base_dur_rows = _select_duration_rows_by_cutoff(base_doc, cutoff=base_k)
    head_dur_rows = _select_duration_rows_by_cutoff(head_doc, cutoff=head_k)

    paired_rows: list[dict[str, Any]] = []
    unpaired_base_only: list[dict[str, Any]] = []
    unpaired_head_only: list[dict[str, Any]] = []
    both_incomplete: list[dict[str, Any]] = []

    ds_base_scores: dict[str, list[float]] = defaultdict(list)
    ds_head_scores: dict[str, list[float]] = defaultdict(list)
    fam_base_scores: dict[str, list[float]] = defaultdict(list)
    fam_head_scores: dict[str, list[float]] = defaultdict(list)

    transition_counts: Counter[tuple[str, str]] = Counter()
    base_diag_counts: Counter[str] = Counter()
    head_diag_counts: Counter[str] = Counter()

    improved = 0
    regressed = 0
    unchanged = 0
    base_binary_pass = 0
    head_binary_pass = 0
    paired_binary_total = 0

    for key in all_keys:
        src, qid = key
        bq = base_qs.get(key)
        hq = head_qs.get(key)
        ref_q = hq or bq or {}
        fam = str(ref_q.get("canonical_family") or ref_q.get("raw_family") or "")
        ds_name = str(ref_q.get("dataset_name") or DATASET_LABELS.get(src, src))
        q_text = str(ref_q.get("question") or "")
        refs = list(ref_q.get("reference_answers") or ())

        b_side = _question_side_summary(bq, base_dur_rows.get(key))
        h_side = _question_side_summary(hq, head_dur_rows.get(key))
        b_ok = b_side["status"] == "succeeded" and b_side["score"] is not None
        h_ok = h_side["status"] == "succeeded" and h_side["score"] is not None

        if b_ok and h_ok:
            b_score = float(b_side["score"])
            h_score = float(h_side["score"])
            delta = round(h_score - b_score, 6)
            if delta > 1e-6:
                outcome_kind = "improved"
                improved += 1
            elif delta < -1e-6:
                outcome_kind = "regressed"
                regressed += 1
            else:
                outcome_kind = "unchanged"
                unchanged += 1

            ds_base_scores[src].append(b_score)
            ds_head_scores[src].append(h_score)
            fam_base_scores[fam].append(b_score)
            fam_head_scores[fam].append(h_score)

            if b_side["passed"] is not None and h_side["passed"] is not None:
                paired_binary_total += 1
                if b_side["passed"]:
                    base_binary_pass += 1
                if h_side["passed"]:
                    head_binary_pass += 1

            b_code = b_side["diag_code"]
            h_code = h_side["diag_code"]
            base_diag_counts[b_code] += 1
            head_diag_counts[h_code] += 1
            if b_code != h_code:
                transition_counts[(b_code, h_code)] += 1

            paired_rows.append(
                {
                    "source_id": src,
                    "dataset_name": ds_name,
                    "query_id": qid,
                    "history_id": str((bq or {}).get("history_id") or (hq or {}).get("history_id") or ""),
                    "canonical_family": fam,
                    "family_label": FAMILY_LABELS.get(fam, fam or "—"),
                    "question": q_text,
                    "reference_answers": refs,
                    "change": outcome_kind,
                    "delta_score": delta,
                    "base": b_side,
                    "head": h_side,
                }
            )
        elif b_ok and not h_ok:
            unpaired_base_only.append(
                {
                    "source_id": src,
                    "dataset_name": ds_name,
                    "query_id": qid,
                    "base_status": b_side["status"],
                    "head_status": h_side["status"],
                    "head_error": h_side["error"],
                }
            )
        elif h_ok and not b_ok:
            unpaired_head_only.append(
                {
                    "source_id": src,
                    "dataset_name": ds_name,
                    "query_id": qid,
                    "base_status": b_side["status"],
                    "head_status": h_side["status"],
                    "base_error": b_side["error"],
                }
            )
        else:
            both_incomplete.append(
                {
                    "source_id": src,
                    "dataset_name": ds_name,
                    "query_id": qid,
                    "base_status": b_side["status"],
                    "head_status": h_side["status"],
                }
            )

    paired_count = len(paired_rows)
    if paired_count > 0:
        base_mean_pct = round(
            sum(r["base"]["score"] for r in paired_rows) / paired_count * 100.0, 2
        )
        head_mean_pct = round(
            sum(r["head"]["score"] for r in paired_rows) / paired_count * 100.0, 2
        )
        delta_mean_pct = round(head_mean_pct - base_mean_pct, 2)
    else:
        base_mean_pct = None
        head_mean_pct = None
        delta_mean_pct = None

    if paired_binary_total > 0:
        base_bin_pct = round(base_binary_pass / paired_binary_total * 100.0, 2)
        head_bin_pct = round(head_binary_pass / paired_binary_total * 100.0, 2)
        delta_bin_pct = round(head_bin_pct - base_bin_pct, 2)
    else:
        base_bin_pct = None
        head_bin_pct = None
        delta_bin_pct = None

    by_dataset = []
    for src in sorted(ds_base_scores.keys()):
        b_vals = ds_base_scores[src]
        h_vals = ds_head_scores[src]
        b_pct = round(sum(b_vals) / len(b_vals) * 100.0, 2)
        h_pct = round(sum(h_vals) / len(h_vals) * 100.0, 2)
        by_dataset.append(
            {
                "source_id": src,
                "dataset_name": DATASET_LABELS.get(src, src),
                "paired_count": len(b_vals),
                "base_mean_score_percent": b_pct,
                "head_mean_score_percent": h_pct,
                "delta_mean_score_percent": round(h_pct - b_pct, 2),
                "improved": sum(
                    1 for b, h in zip(b_vals, h_vals) if h - b > 1e-6
                ),
                "regressed": sum(
                    1 for b, h in zip(b_vals, h_vals) if h - b < -1e-6
                ),
            }
        )

    by_family = []
    for fam in sorted(fam_base_scores.keys()):
        b_vals = fam_base_scores[fam]
        h_vals = fam_head_scores[fam]
        b_pct = round(sum(b_vals) / len(b_vals) * 100.0, 2)
        h_pct = round(sum(h_vals) / len(h_vals) * 100.0, 2)
        by_family.append(
            {
                "canonical_family": fam,
                "family_label": FAMILY_LABELS.get(fam, fam or "—"),
                "paired_count": len(b_vals),
                "base_mean_score_percent": b_pct,
                "head_mean_score_percent": h_pct,
                "delta_mean_score_percent": round(h_pct - b_pct, 2),
                "improved": sum(
                    1 for b, h in zip(b_vals, h_vals) if h - b > 1e-6
                ),
                "regressed": sum(
                    1 for b, h in zip(b_vals, h_vals) if h - b < -1e-6
                ),
            }
        )

    root_cause_transitions = [
        {
            "from_code": src_code,
            "from_label": failure_label(src_code),
            "to_code": dst_code,
            "to_label": failure_label(dst_code),
            "count": cnt,
            "direction": (
                "regressed"
                if src_code == "passed" and dst_code != "passed"
                else ("improved" if src_code != "passed" and dst_code == "passed" else "shifted")
            ),
        }
        for (src_code, dst_code), cnt in transition_counts.most_common()
    ]

    all_diag_codes = sorted(set(base_diag_counts.keys()) | set(head_diag_counts.keys()))
    root_cause_deltas = [
        {
            "code": code,
            "label": failure_label(code),
            "base_count": base_diag_counts.get(code, 0),
            "head_count": head_diag_counts.get(code, 0),
            "delta_count": head_diag_counts.get(code, 0) - base_diag_counts.get(code, 0),
        }
        for code in all_diag_codes
    ]

    # Sort questions: regressed (worst drop first), improved (largest gain first), unchanged.
    change_order = {"regressed": 0, "improved": 1, "unchanged": 2}
    paired_rows.sort(
        key=lambda r: (
            change_order[r["change"]],
            r["delta_score"] if r["change"] == "regressed" else -r["delta_score"],
            r["source_id"],
            r["query_id"],
        )
    )

    # Evaluate regression gate rules.
    triggered_rules: list[dict[str, Any]] = []
    if paired_count == 0:
        triggered_rules.append(
            {
                "rule": "no_paired_questions",
                "threshold": 1,
                "actual": 0,
                "message": (
                    f"共同成功配对题数为 0（并集 {len(all_keys)} 题，"
                    f"Base 独有 {len(unpaired_base_only)} / Head 独有 {len(unpaired_head_only)} / "
                    f"双边未完成 {len(both_incomplete)}），无法证明无回归"
                ),
            }
        )
    if (
        delta_mean_pct is not None
        and max_score_drop_pct is not None
        and delta_mean_pct < -float(max_score_drop_pct)
    ):
        triggered_rules.append(
            {
                "rule": "max_score_drop_pct",
                "threshold": -abs(float(max_score_drop_pct)),
                "actual": delta_mean_pct,
                "message": (
                    f"配对均分下降 {abs(delta_mean_pct):.2f}pp（{base_mean_pct:.2f}% -> {head_mean_pct:.2f}%），"
                    f"超过阈值 {abs(float(max_score_drop_pct)):.2f}pp"
                ),
            }
        )
    if (
        max_regressed_count is not None
        and regressed > int(max_regressed_count)
    ):
        triggered_rules.append(
            {
                "rule": "max_regressed_count",
                "threshold": int(max_regressed_count),
                "actual": regressed,
                "message": f"退化题数 {regressed} 超过阈值 {int(max_regressed_count)}",
            }
        )
    if max_root_cause_spike is not None:
        for item in root_cause_deltas:
            if item["code"] != "passed" and item["delta_count"] > int(max_root_cause_spike):
                triggered_rules.append(
                    {
                        "rule": "max_root_cause_spike",
                        "code": item["code"],
                        "threshold": int(max_root_cause_spike),
                        "actual": item["delta_count"],
                        "message": (
                            f"错因「{item['label']}」净增 +{item['delta_count']} 题"
                            f"（{item['base_count']} -> {item['head_count']}），超过阈值 {int(max_root_cause_spike)}"
                        ),
                    }
                )

    top_regressions = [
        {
            "source_id": r["source_id"],
            "dataset_name": r["dataset_name"],
            "query_id": r["query_id"],
            "family_label": r["family_label"],
            "base_score": r["base"]["score"],
            "head_score": r["head"]["score"],
            "delta_score": r["delta_score"],
            "transition": f"{r['base']['diag_label']} → {r['head']['diag_label']}",
        }
        for r in paired_rows
        if r["change"] == "regressed"
    ][:10]

    def _opt_delta(a: Any, b: Any, digits: int = 2) -> float | None:
        if _is_finite_number(a) and _is_finite_number(b):
            return round(float(b) - float(a), digits)
        return None

    # Paired latency comparison (strictly on paired succeeded questions for retrieval/E2E)
    # Reuse pre-extracted duration rows for paired latency comparison.
    paired_ret_base: list[float] = []
    paired_ret_head: list[float] = []
    paired_local_base: list[float] = []
    paired_local_head: list[float] = []
    paired_cold_base: list[float] = []
    paired_cold_head: list[float] = []
    paired_warm_base: list[float] = []
    paired_warm_head: list[float] = []
    paired_e2e_base: list[float] = []
    paired_e2e_head: list[float] = []
    paired_e2e_cold_base: list[float] = []
    paired_e2e_cold_head: list[float] = []
    for pr in paired_rows:
        pkey = (pr["source_id"], pr["query_id"])
        b_row = base_dur_rows.get(pkey)
        h_row = head_dur_rows.get(pkey)
        b_ret, b_loc, b_state = _extract_row_retrieval_ms(b_row)
        h_ret, h_loc, h_state = _extract_row_retrieval_ms(h_row)
        if b_ret is not None and h_ret is not None:
            paired_ret_base.append(b_ret)
            paired_ret_head.append(h_ret)
            if b_state == "cold" and h_state == "cold":
                paired_cold_base.append(b_ret)
                paired_cold_head.append(h_ret)
            elif b_state == "warm" and h_state == "warm":
                paired_warm_base.append(b_ret)
                paired_warm_head.append(h_ret)
        if b_loc is not None and h_loc is not None:
            paired_local_base.append(b_loc)
            paired_local_head.append(h_loc)
        b_e2e = _extract_row_user_e2e_s(b_row)
        h_e2e = _extract_row_user_e2e_s(h_row)
        if b_e2e is not None and h_e2e is not None:
            paired_e2e_base.append(b_e2e)
            paired_e2e_head.append(h_e2e)
            b_ans_state = str((b_row or {}).get("answer_cache_state") or "")
            h_ans_state = str((h_row or {}).get("answer_cache_state") or "")
            if (
                b_ans_state == "cold"
                and h_ans_state == "cold"
                and b_state != "warm"
                and h_state != "warm"
            ):
                paired_e2e_cold_base.append(b_e2e)
                paired_e2e_cold_head.append(h_e2e)

    def _dist_pair(b_vals: list[float], h_vals: list[float], digits: int = 2) -> dict[str, Any]:
        bd = compute_distribution(b_vals, digits=digits)
        hd = compute_distribution(h_vals, digits=digits)
        return {
            "paired_count": min(bd["count"], hd["count"]),
            "base": bd,
            "head": hd,
            "delta_p50": _opt_delta(bd["p50"], hd["p50"], digits),
            "delta_p50_pct": compute_relative_increase_pct(bd["p50"], hd["p50"]),
            "delta_p95": _opt_delta(bd["p95"], hd["p95"], digits),
            "delta_p95_pct": compute_relative_increase_pct(bd["p95"], hd["p95"]),
        }

    ret_all_cmp = _dist_pair(paired_ret_base, paired_ret_head, digits=1)
    ret_local_cmp = _dist_pair(paired_local_base, paired_local_head, digits=1)
    ret_cold_cmp = _dist_pair(paired_cold_base, paired_cold_head, digits=1)
    ret_warm_cmp = _dist_pair(paired_warm_base, paired_warm_head, digits=1)
    e2e_cmp = _dist_pair(paired_e2e_base, paired_e2e_head, digits=3)
    e2e_cold_cmp = _dist_pair(paired_e2e_cold_base, paired_e2e_cold_head, digits=3)

    # Choose fairest retrieval gate basis: matched cold/warm cache state -> local engine -> net retrieval
    if ret_cold_cmp["paired_count"] >= DEFAULT_LATENCY_GATE_MIN_SAMPLES:
        ret_gate_basis = "paired_both_cold_net_ms"
        ret_gate_label = "配对冷检索 P95"
        ret_gate_pair = ret_cold_cmp
    elif ret_warm_cmp["paired_count"] >= DEFAULT_LATENCY_GATE_MIN_SAMPLES:
        ret_gate_basis = "paired_both_warm_net_ms"
        ret_gate_label = "配对暖检索 P95"
        ret_gate_pair = ret_warm_cmp
    elif ret_local_cmp["paired_count"] >= DEFAULT_LATENCY_GATE_MIN_SAMPLES:
        ret_gate_basis = "paired_local_engine_ms"
        ret_gate_label = "配对本地引擎检索 P95（冷暖不可比，自动降级至本地引擎）"
        ret_gate_pair = ret_local_cmp
    else:
        ret_gate_basis = "paired_all_net_ms"
        ret_gate_label = "配对检索净耗时 P95"
        ret_gate_pair = ret_all_cmp

    ret_gate_eval = evaluate_latency_gate(
        rule_name="max_retrieval_p95_increase_pct",
        label=ret_gate_label,
        base_ms=ret_gate_pair["base"]["p95"],
        head_ms=ret_gate_pair["head"]["p95"],
        sample_count=ret_gate_pair["paired_count"],
        max_increase_pct=max_retrieval_p95_increase_pct,
    )
    if ret_gate_eval.get("triggered"):
        triggered_rules.append(
            {
                "rule": "max_retrieval_p95_increase_pct",
                "basis": ret_gate_basis,
                "threshold": float(max_retrieval_p95_increase_pct),
                "actual": ret_gate_eval["increase_pct"],
                "message": ret_gate_eval["message"],
            }
        )

    # Run-level write comparison (from latency_profile.write)
    base_lp_w = ((base_doc.get("5_question_duration_by_stage") or {}).get("latency_profile") or {}).get("write") or {}
    head_lp_w = ((head_doc.get("5_question_duration_by_stage") or {}).get("latency_profile") or {}).get("write") or {}
    base_w_mode = str(base_lp_w.get("write_mode") or "unknown")
    head_w_mode = str(head_lp_w.get("write_mode") or "unknown")
    base_w_ack = base_lp_w.get("add_ack_ms") if isinstance(base_lp_w.get("add_ack_ms"), Mapping) else {}
    head_w_ack = head_lp_w.get("add_ack_ms") if isinstance(head_lp_w.get("add_ack_ms"), Mapping) else {}
    base_w_ready = base_lp_w.get("add_ready_ms") if isinstance(base_lp_w.get("add_ready_ms"), Mapping) else {}
    head_w_ready = head_lp_w.get("add_ready_ms") if isinstance(head_lp_w.get("add_ready_ms"), Mapping) else {}
    base_w_eff = base_lp_w.get("effective_turn_ms") if isinstance(base_lp_w.get("effective_turn_ms"), Mapping) else {}
    head_w_eff = head_lp_w.get("effective_turn_ms") if isinstance(head_lp_w.get("effective_turn_ms"), Mapping) else {}
    # Sample count MUST match the exact distribution dimension being gated (never substitute event_count!).
    # - Sync mode: gate on per-turn add_ack_ms P95 with min(base_ack_count, head_ack_count).
    # - Async/cross-mode: prefer per-turn add_ready_ms P95 when both sides have >= min_samples;
    #   otherwise fall back to history-level effective_turn_ms P95 with its true history count.
    is_async_write_cmp = (base_w_mode == "async" or head_w_mode == "async")
    ready_pair_n = min(int(base_w_ready.get("count") or 0), int(head_w_ready.get("count") or 0))
    if is_async_write_cmp:
        if ready_pair_n >= DEFAULT_LATENCY_GATE_MIN_SAMPLES:
            w_gate_basis = "per_turn_add_ready_ms"
            w_gate_label = "单轮写入就绪 P95（含异步抽取）"
            w_gate_base_p95 = base_w_ready.get("p95")
            w_gate_head_p95 = head_w_ready.get("p95")
            w_gate_n = ready_pair_n
        else:
            w_gate_basis = "per_history_effective_turn_ms"
            w_gate_label = "历史均摊写入 P95（含异步排空）"
            w_gate_base_p95 = base_w_eff.get("p95")
            w_gate_head_p95 = head_w_eff.get("p95")
            w_gate_n = min(int(base_w_eff.get("count") or 0), int(head_w_eff.get("count") or 0))
    else:
        w_gate_basis = "per_turn_add_ack_ms"
        w_gate_label = "单轮写入 P95"
        w_gate_base_p95 = base_w_ack.get("p95")
        w_gate_head_p95 = head_w_ack.get("p95")
        w_gate_n = min(int(base_w_ack.get("count") or 0), int(head_w_ack.get("count") or 0))
    base_w_reused = int(base_lp_w.get("reused_histories_count") or 0)
    head_w_reused = int(head_lp_w.get("reused_histories_count") or 0)
    write_not_comparable_due_to_history_reuse = (base_w_reused > 0 or head_w_reused > 0)
    write_gate_eval = evaluate_latency_gate(
        rule_name="max_add_turn_p95_increase_pct",
        label=w_gate_label,
        base_ms=w_gate_base_p95,
        head_ms=w_gate_head_p95,
        sample_count=w_gate_n,
        max_increase_pct=max_add_turn_p95_increase_pct,
    )
    if write_gate_eval.get("triggered") and not write_not_comparable_due_to_history_reuse:
        triggered_rules.append(
            {
                "rule": "max_add_turn_p95_increase_pct",
                "basis": w_gate_basis,
                "threshold": float(max_add_turn_p95_increase_pct),
                "actual": write_gate_eval["increase_pct"],
                "message": write_gate_eval["message"],
            }
        )

    base_hit_pct = (
        float(base_meta["llm_cache_hit_rate_percent"])
        if _is_finite_number(base_meta.get("llm_cache_hit_rate_percent"))
        else None
    )
    head_hit_pct = (
        float(head_meta["llm_cache_hit_rate_percent"])
        if _is_finite_number(head_meta.get("llm_cache_hit_rate_percent"))
        else None
    )
    hit_delta_pct = _opt_delta(base_hit_pct, head_hit_pct, 2)
    cache_warnings: list[str] = []
    if (base_hit_pct is not None and base_hit_pct > 0.0) or (
        head_hit_pct is not None and head_hit_pct > 0.0
    ):
        cache_warnings.append("cache_hit_rate_nonzero")
    if hit_delta_pct is not None and abs(hit_delta_pct) > 5.0:
        cache_warnings.append("cache_hit_rate_diff_exceeds_5pct")
    cache_comparable = len(cache_warnings) == 0
    cache_comparability = {
        "comparable": cache_comparable,
        "status": (
            "comparable" if cache_comparable else "not_comparable_due_to_cache"
        ),
        "warnings": cache_warnings,
        "base_llm_cache_hit_rate_percent": base_hit_pct,
        "head_llm_cache_hit_rate_percent": head_hit_pct,
        "delta_llm_cache_hit_rate_percent": hit_delta_pct,
        "message": (
            ""
            if cache_comparable
            else (
                f"LLM 缓存命中率 Base={_fmt_pct(base_hit_pct)} / Head={_fmt_pct(head_hit_pct)}"
                f"（差值 {_fmt_pct(hit_delta_pct, signed=True)}）；含缓存命中的端到端/总耗时变化不可直接归因为算法加速，"
                "请优先参考双冷/本地引擎口径或在 cache_mode=bypass 下复测。"
            )
        ),
    }

    latency_comparison = {
        "write": {
            "base_mode": base_w_mode,
            "head_mode": head_w_mode,
            "base_reused_histories": base_w_reused,
            "head_reused_histories": head_w_reused,
            "comparability_status": (
                "not_comparable_due_to_history_reuse"
                if write_not_comparable_due_to_history_reuse
                else "comparable"
            ),
            "not_comparable_due_to_history_reuse": write_not_comparable_due_to_history_reuse,
            "gate_basis": w_gate_basis,
            "base_ack_p50_ms": base_w_ack.get("p50"),
            "head_ack_p50_ms": head_w_ack.get("p50"),
            "delta_ack_p50_pct": compute_relative_increase_pct(base_w_ack.get("p50"), head_w_ack.get("p50")),
            "base_ack_p95_ms": base_w_ack.get("p95"),
            "head_ack_p95_ms": head_w_ack.get("p95"),
            "delta_ack_p95_pct": compute_relative_increase_pct(base_w_ack.get("p95"), head_w_ack.get("p95")),
            "base_effective_mean_ms": base_lp_w.get("weighted_effective_turn_ms"),
            "head_effective_mean_ms": head_lp_w.get("weighted_effective_turn_ms"),
            "delta_effective_mean_pct": compute_relative_increase_pct(
                base_lp_w.get("weighted_effective_turn_ms"),
                head_lp_w.get("weighted_effective_turn_ms"),
            ),
            "gate": write_gate_eval,
        },
        "retrieval_paired_net_ms": ret_all_cmp,
        "retrieval_paired_local_ms": ret_local_cmp,
        "retrieval_paired_both_cold_ms": ret_cold_cmp,
        "retrieval_paired_both_warm_ms": ret_warm_cmp,
        "retrieval_gate_basis": ret_gate_basis,
        "retrieval_gate": ret_gate_eval,
        "user_e2e_paired_seconds": e2e_cmp,
        "user_e2e_paired_both_cold_seconds": e2e_cold_cmp,
        "cache_comparability": cache_comparability,
    }

    cost_comparison = {
        "total_wall_seconds": {
            "base": base_meta["total_wall_seconds"],
            "head": head_meta["total_wall_seconds"],
            "delta": _opt_delta(
                base_meta["total_wall_seconds"], head_meta["total_wall_seconds"], 2
            ),
        },
        "llm_total_tokens": {
            "base": base_meta["llm_total_tokens"],
            "head": head_meta["llm_total_tokens"],
            "delta": _opt_delta(
                base_meta["llm_total_tokens"], head_meta["llm_total_tokens"], 0
            ),
        },
        "embedding_total_tokens": {
            "base": base_meta["embedding_total_tokens"],
            "head": head_meta["embedding_total_tokens"],
            "delta": _opt_delta(
                base_meta["embedding_total_tokens"],
                head_meta["embedding_total_tokens"],
                0,
            ),
        },
        "llm_cache_hit_rate_percent": {
            "base": base_meta["llm_cache_hit_rate_percent"],
            "head": head_meta["llm_cache_hit_rate_percent"],
            "delta": _opt_delta(
                base_meta["llm_cache_hit_rate_percent"],
                head_meta["llm_cache_hit_rate_percent"],
                2,
            ),
        },
    }

    config_diff = _build_report_config_diff(base_doc, head_doc)

    doc: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "cutoff": {"base": base_k, "head": head_k},
        "base": base_meta,
        "head": head_meta,
        "config_diff": config_diff,
        "paired_summary": {
            "total_union_questions": len(all_keys),
            "paired_count": paired_count,
            "unpaired_base_only_count": len(unpaired_base_only),
            "unpaired_head_only_count": len(unpaired_head_only),
            "both_incomplete_count": len(both_incomplete),
            "base_mean_score_percent": base_mean_pct,
            "head_mean_score_percent": head_mean_pct,
            "delta_mean_score_percent": delta_mean_pct,
            "paired_binary_total": paired_binary_total,
            "base_binary_accuracy_percent": base_bin_pct,
            "head_binary_accuracy_percent": head_bin_pct,
            "delta_binary_accuracy_percent": delta_bin_pct,
            "improved_count": improved,
            "regressed_count": regressed,
            "unchanged_count": unchanged,
            "net_wins": improved - regressed,
        },
        "by_dataset": by_dataset,
        "by_family": by_family,
        "root_cause_transitions": root_cause_transitions,
        "root_cause_deltas": root_cause_deltas,
        "cost_comparison": cost_comparison,
        "latency_comparison": latency_comparison,
        "regression_gate": {
            "passed": len(triggered_rules) == 0,
            "triggered": len(triggered_rules) > 0,
            "triggered_rules": triggered_rules,
            "thresholds": {
                "max_score_drop_pct": max_score_drop_pct,
                "max_regressed_count": max_regressed_count,
                "max_root_cause_spike": max_root_cause_spike,
                "max_retrieval_p95_increase_pct": max_retrieval_p95_increase_pct,
                "max_add_turn_p95_increase_pct": max_add_turn_p95_increase_pct,
            },
            "top_regressions": top_regressions,
        },
        "questions": paired_rows,
        "unpaired": {
            "base_only": unpaired_base_only,
            "head_only": unpaired_head_only,
            "both_incomplete": both_incomplete,
        },
    }
    doc = _sanitize_json_value(doc)
    hashable_doc = {k: v for k, v in doc.items() if k != "generated_at"}
    doc["diff_content_sha256"] = hashlib.sha256(
        json.dumps(
            hashable_doc,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return doc


def build_regression_webhook_payload(
    diff_doc: Mapping[str, Any],
    *,
    diff_paths: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    ps = diff_doc["paired_summary"]
    gate = diff_doc["regression_gate"]
    base = diff_doc["base"]
    head = diff_doc["head"]
    return {
        "event": "daily_evaluation_regression_alert",
        "status": "regression_detected" if not gate["passed"] else "ok",
        "generated_at": diff_doc["generated_at"],
        "subject_id": head["subject_id"],
        "config_group": head["config_group"],
        "selection_key": head["selection_key"],
        "commit_range": f"{base['commit'] or '?'}..{head['commit'] or '?'}",
        "paired_count": ps["paired_count"],
        "base_mean_score_percent": ps["base_mean_score_percent"],
        "head_mean_score_percent": ps["head_mean_score_percent"],
        "delta_mean_score_percent": ps["delta_mean_score_percent"],
        "improved_count": ps["improved_count"],
        "regressed_count": ps["regressed_count"],
        "triggered_rules": gate["triggered_rules"],
        "top_regressions": gate["top_regressions"][:5],
        "root_cause_transitions": diff_doc["root_cause_transitions"][:6],
        "diff_paths": dict(diff_paths) if diff_paths else None,
    }


_RET_GATE_BASIS_LABELS: dict[str, str] = {
    "paired_both_cold_net_ms": "同题冷请求净耗时 P95",
    "paired_both_warm_net_ms": "同题暖缓存净耗时 P95",
    "paired_local_engine_ms": "本地引擎检索 P95（冷暖占比不可比，自动降级至本地引擎）",
    "paired_all_net_ms": "配对检索净耗时 P95",
}

_WRITE_GATE_BASIS_LABELS: dict[str, str] = {
    "per_turn_add_ack_ms": "同步单轮写入接口 P95（add_ack_ms）",
    "per_turn_add_ready_ms": "异步单轮写入就绪 P95（add_ready_ms）",
    "per_history_effective_turn_ms": "按历史均摊写入 P95（含异步排空 effective_turn_ms）",
}


def _fmt_latency_gate_basis_note(lat_cmp: Mapping[str, Any]) -> str:
    parts: list[str] = []
    ret_basis = str(lat_cmp.get("retrieval_gate_basis") or "").strip()
    if ret_basis:
        parts.append(
            f"检索门禁口径：{_RET_GATE_BASIS_LABELS.get(ret_basis, ret_basis)}"
        )
    lw = lat_cmp.get("write") if isinstance(lat_cmp.get("write"), Mapping) else {}
    w_basis = str(lw.get("gate_basis") or "").strip()
    if w_basis:
        parts.append(
            f"写入门禁口径：{_WRITE_GATE_BASIS_LABELS.get(w_basis, w_basis)}"
        )
    return " · ".join(parts)


def render_daily_diff_markdown(diff_doc: Mapping[str, Any]) -> str:
    base = diff_doc["base"]
    head = diff_doc["head"]
    ps = diff_doc["paired_summary"]
    gate = diff_doc["regression_gate"]

    cutoff_info = diff_doc.get("cutoff") or {}
    cutoff_k = cutoff_info.get("base", base.get("primary_cutoff", 50))
    lines = [
        f"# 同题配对 Diff 报告：{_md_cell(base['label'])} vs {_md_cell(head['label'])}",
        "",
        f"> 生成时间：{diff_doc['generated_at']} | 检索深度：**Top {cutoff_k}** | 门禁结论：**{'通过 (PASS)' if gate['passed'] else '触发回归告警 (FAIL)'}**",
        "",
        "## 1. 运行元信息与配对总览",
        "",
        "| 维度 | Base（基准） | Head（对比） | 变化 |",
        "| --- | --- | --- | --- |",
        f"| 运行目录 | `{_md_cell(base['run_dir'])}` | `{_md_cell(head['run_dir'])}` | — |",
        f"| 日期 / Commit | {_md_cell(base['run_date'])} / `{_md_cell(base['commit'] or '—')}` | {_md_cell(head['run_date'])} / `{_md_cell(head['commit'] or '—')}` | — |",
        f"| 原始完成题数 | {base['succeeded_questions']}/{base['planned_questions']} | {head['succeeded_questions']}/{head['planned_questions']} | 共同配对 **{ps['paired_count']}** 题 |",
        f"| **配对均分** | **{_fmt_pct(ps['base_mean_score_percent'])}** | **{_fmt_pct(ps['head_mean_score_percent'])}** | **{_fmt_pct(ps['delta_mean_score_percent'], signed=True)}** |",
        f"| 配对对错题正确率 | {_fmt_pct(ps['base_binary_accuracy_percent'])} | {_fmt_pct(ps['head_binary_accuracy_percent'])} | {_fmt_pct(ps['delta_binary_accuracy_percent'], signed=True)} |",
        f"| 胜负统计 | 退化 **{ps['regressed_count']}** 题 | 修复 **{ps['improved_count']}** 题 | 净胜 {ps['net_wins']:+d} 题（持平 {ps['unchanged_count']}） |",
        f"| 总耗时（秒） | {_fmt_num(base['total_wall_seconds'], digits=1)} | {_fmt_num(head['total_wall_seconds'], digits=1)} | {_fmt_num(diff_doc['cost_comparison']['total_wall_seconds']['delta'], digits=1)} |",
        f"| LLM Token | {_fmt_num(base['llm_total_tokens'])} | {_fmt_num(head['llm_total_tokens'])} | {_fmt_num(diff_doc['cost_comparison']['llm_total_tokens']['delta'])} |",
        "",
    ]

    if gate["triggered_rules"]:
        lines.append("### 回归告警触发项")
        lines.append("")
        for rule in gate["triggered_rules"]:
            lines.append(f"- **{rule['rule']}**：{rule['message']}")
        lines.append("")

    if diff_doc["by_dataset"]:
        lines.extend(
            [
                "## 2. 分数据集配对对比",
                "",
                "| 数据集 | 配对题数 | Base 均分 | Head 均分 | 净变化 | 修复 / 退化 |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in diff_doc["by_dataset"]:
            lines.append(
                f"| {_md_cell(row['dataset_name'])} | {row['paired_count']} | "
                f"{_fmt_pct(row['base_mean_score_percent'])} | {_fmt_pct(row['head_mean_score_percent'])} | "
                f"{_fmt_pct(row['delta_mean_score_percent'], signed=True)} | +{row['improved']} / -{row['regressed']} |"
            )
        lines.append("")

    cfg_diff = diff_doc.get("config_diff") or {}
    if cfg_diff.get("changes"):
        lines.extend(["## 0. 配置与模型差异（Config Diff）", ""])
        if cfg_diff.get("judge_changed"):
            lines.append(
                f"> **注意：Judge 判分模型发生变化**（`{cfg_diff.get('base_judge_model')}` → `{cfg_diff.get('head_judge_model')}`），分数变化可能受判分口径影响。"
            )
            lines.append("")
        lines.extend([
            "| 参数路径 | 变更 | Base | Head |",
            "| --- | --- | --- | --- |",
        ])
        for ch in cfg_diff["changes"][:30]:
            lines.append(
                f"| `{_md_cell(ch['path'])}` | {_md_cell(ch['kind'])} | `{_md_cell(json.dumps(ch.get('base'), ensure_ascii=False))}` | `{_md_cell(json.dumps(ch.get('head'), ensure_ascii=False))}` |"
            )
        lines.append("")

    if diff_doc.get("by_family"):
        lines.extend(
            [
                "## 2.5 分题型配对对比",
                "",
                "| 题型 | 配对题数 | Base 均分 | Head 均分 | 净变化 | 修复 / 退化 |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in diff_doc["by_family"]:
            lines.append(
                f"| {_md_cell(row['family_label'])} | {row['paired_count']} | "
                f"{_fmt_pct(row['base_mean_score_percent'])} | {_fmt_pct(row['head_mean_score_percent'])} | "
                f"{_fmt_pct(row['delta_mean_score_percent'], signed=True)} | +{row['improved']} / -{row['regressed']} |"
            )
        lines.append("")

    if diff_doc["root_cause_transitions"]:
        lines.extend(
            [
                "## 3. 根因迁移矩阵",
                "",
                "| Base 根因 | → | Head 根因 | 题数 | 方向 |",
                "| --- | :---: | --- | ---: | --- |",
            ]
        )
        for tr in diff_doc["root_cause_transitions"]:
            lines.append(
                f"| {_md_cell(tr['from_label'])} | → | {_md_cell(tr['to_label'])} | {tr['count']} | {_md_cell(tr['direction'])} |"
            )
        lines.append("")

    lat_cmp = diff_doc.get("latency_comparison") or {}
    if lat_cmp:
        lw = lat_cmp.get("write") or {}
        lr = lat_cmp.get("retrieval_paired_net_ms") or {}
        ll = lat_cmp.get("retrieval_paired_local_ms") or {}
        le = lat_cmp.get("user_e2e_paired_seconds") or {}
        le_cold = lat_cmp.get("user_e2e_paired_both_cold_seconds") or {}
        cache_cmp = lat_cmp.get("cache_comparability") or {}
        ret_basis_note = _fmt_latency_gate_basis_note(lat_cmp)
        cache_warn_lines = (
            [
                f"> **⚠️ 时延不可直接对比（`{cache_cmp.get('status')}`）**：{cache_cmp.get('message')}",
                "",
            ]
            if isinstance(cache_cmp, Mapping) and not cache_cmp.get("comparable", True)
            else []
        )
        cold_e2e_lines = (
            [
                f"| 配对用户侧 E2E P50 / P95（s，双冷无缓存） | {le_cold.get('paired_count', 0)} | {_fmt_num((le_cold.get('base') or {}).get('p50'), digits=2)} / {_fmt_num((le_cold.get('base') or {}).get('p95'), digits=2)} | {_fmt_num((le_cold.get('head') or {}).get('p50'), digits=2)} / {_fmt_num((le_cold.get('head') or {}).get('p95'), digits=2)} | {_fmt_pct(le_cold.get('delta_p95_pct'), signed=True)} (P95) |",
            ]
            if (le_cold.get("paired_count") or 0) > 0
            else []
        )
        lines.extend(
            [
                "## 配对时延对比（写入 / 检索 / 用户侧 E2E）",
                "",
                *cache_warn_lines,
                *([] if not ret_basis_note else [f"> {ret_basis_note}", ""]),
                "| 指标 | 样本数 | Base | Head | 相对变化 |",
                "| --- | ---: | ---: | ---: | ---: |",
                f"| 写入单轮 P50 / P95（ms/turn） | — | {_fmt_num(lw.get('base_ack_p50_ms'), digits=1)} / {_fmt_num(lw.get('base_ack_p95_ms'), digits=1)} | {_fmt_num(lw.get('head_ack_p50_ms'), digits=1)} / {_fmt_num(lw.get('head_ack_p95_ms'), digits=1)} | {_fmt_pct(lw.get('delta_ack_p95_pct'), signed=True)} (P95) |",
                f"| 写入端到端均摊（含异步排空，ms/turn） | — | {_fmt_num(lw.get('base_effective_mean_ms'), digits=1)} | {_fmt_num(lw.get('head_effective_mean_ms'), digits=1)} | {_fmt_pct(lw.get('delta_effective_mean_pct'), signed=True)} |",
                f"| 配对检索净耗时 P50 / P95（ms） | {lr.get('paired_count', 0)} | {_fmt_num((lr.get('base') or {}).get('p50'), digits=1)} / {_fmt_num((lr.get('base') or {}).get('p95'), digits=1)} | {_fmt_num((lr.get('head') or {}).get('p50'), digits=1)} / {_fmt_num((lr.get('head') or {}).get('p95'), digits=1)} | {_fmt_pct(lr.get('delta_p95_pct'), signed=True)} (P95) |",
                f"| 配对检索本地引擎 P50 / P95（ms） | {ll.get('paired_count', 0)} | {_fmt_num((ll.get('base') or {}).get('p50'), digits=1)} / {_fmt_num((ll.get('base') or {}).get('p95'), digits=1)} | {_fmt_num((ll.get('head') or {}).get('p50'), digits=1)} / {_fmt_num((ll.get('head') or {}).get('p95'), digits=1)} | {_fmt_pct(ll.get('delta_p95_pct'), signed=True)} (P95) |",
                f"| 配对用户侧 E2E P50 / P95（s，不含判分） | {le.get('paired_count', 0)} | {_fmt_num((le.get('base') or {}).get('p50'), digits=2)} / {_fmt_num((le.get('base') or {}).get('p95'), digits=2)} | {_fmt_num((le.get('head') or {}).get('p50'), digits=2)} / {_fmt_num((le.get('head') or {}).get('p95'), digits=2)} | {_fmt_pct(le.get('delta_p95_pct'), signed=True)} (P95) |",
                *cold_e2e_lines,
                "",
            ]
        )

    changed_qs = [q for q in diff_doc["questions"] if q["change"] != "unchanged"]
    lines.extend(
        [
            f"## 4. 变化题目明细（共 {len(changed_qs)} 题）",
            "",
        ]
    )
    if changed_qs:
        lines.extend(
            [
                "| 变化 | 题目 ID | 数据集 | 题型 | Base 分数/根因 | Head 分数/根因 | 分差 |",
                "| --- | --- | --- | --- | --- | --- | ---: |",
            ]
        )
        for q in changed_qs:
            tag = "退化" if q["change"] == "regressed" else "修复"
            lines.append(
                f"| {tag} | `{_md_cell(q['query_id'])}` | {_md_cell(q['dataset_name'])} | {_md_cell(q['family_label'])} | "
                f"{_md_cell(q['base']['result_label'])}（{_md_cell(q['base']['diag_label'])}） | "
                f"{_md_cell(q['head']['result_label'])}（{_md_cell(q['head']['diag_label'])}） | "
                f"{q['delta_score']:+.3f} |"
            )
    else:
        lines.append("配对题目中无任何分数变化。")
    unpaired = diff_doc.get("unpaired") or {}
    unpaired_rows: list[tuple[str, Mapping[str, Any]]] = []
    for bucket_label, key in (
        ("仅 Base 完成", "base_only"),
        ("仅 Head 完成", "head_only"),
        ("双边均未完成", "both_incomplete"),
    ):
        for item in unpaired.get(key) or ():
            if isinstance(item, Mapping):
                unpaired_rows.append((bucket_label, item))
    if unpaired_rows:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>未进入配对交集的单边/未完成题目隔离清单（共 {len(unpaired_rows)} 题，点击展开）</summary>",
                "",
                "| 隔离分组 | 题目 ID | 数据集 | Base 状态 | Head 状态 |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for bucket_label, item in unpaired_rows:
            base_st = item.get("base_status") or (item.get("base") or {}).get("status")
            head_st = item.get("head_status") or (item.get("head") or {}).get("status")
            lines.append(
                f"| {bucket_label} | `{_md_cell(item.get('query_id'))}` | "
                f"{_md_cell(item.get('dataset_name') or item.get('source_id'))} | "
                f"{_md_cell(base_st)} | "
                f"{_md_cell(head_st)} |"
            )
        lines.extend(["", "</details>"])
    lines.append("")
    return "\n".join(lines)


def _score_badge_html(side: Mapping[str, Any]) -> str:
    label = str(side.get("result_label") or "—")
    score = side.get("score")
    if label == "对":
        return '<span class="badge pass">对</span>'
    if label == "错":
        return '<span class="badge fail">错</span>'
    if _is_finite_number(score):
        v = float(score)
        if v >= 1.0 - 1e-6:
            return f'<span class="badge pass">满分 {v:.3f}</span>'
        if v > 1e-6:
            return f'<span class="badge warn">部分 {v:.3f}</span>'
        if v < -1e-6:
            return f'<span class="badge fail">负分 {v:.3f}</span>'
        return f'<span class="badge fail">零分 {v:.3f}</span>'
    return f'<span class="badge neutral">{escape(label)}</span>'


def render_daily_diff_html(
    diff_doc: Mapping[str, Any],
    *,
    console_tasks: Sequence[Mapping[str, str]] | None = None,
    back_href: str | None = None,
    back_label: str | None = None,
    comparison_href: str | None = None,
    export_base_href: str | None = None,
) -> str:
    base = diff_doc["base"]
    head = diff_doc["head"]
    ps = diff_doc["paired_summary"]
    gate = diff_doc["regression_gate"]

    banner_cls = "banner pass" if gate["passed"] else "banner fail"
    banner_title = "回归门禁通过（PASS）" if gate["passed"] else "检测到指标退化（REGRESSION ALERT）"
    rule_items = "".join(
        f"<li><strong>{escape(str(r['rule']))}</strong>：{escape(str(r['message']))}</li>"
        for r in gate["triggered_rules"]
    )
    banner_body = (
        f'<ul class="compact-list" style="margin-top:4px">{rule_items}</ul>'
        if rule_items
        else "<div>配对指标均在设定阈值范围内。</div>"
    )

    ds_rows_html = "".join(
        "<tr>"
        f'<td class="col-nowrap"><strong>{escape(r["dataset_name"])}</strong></td>'
        f'<td class="num">{r["paired_count"]}</td>'
        f'<td class="num">{render_score_bar_html(r["base_mean_score_percent"])}</td>'
        f'<td class="num">{render_score_bar_html(r["head_mean_score_percent"])}</td>'
        f'<td class="num">{render_delta_bar_html(r["delta_mean_score_percent"])}</td>'
        f'<td class="num"><span class="badge pass">+{r["improved"]}</span> <span class="badge fail">-{r["regressed"]}</span></td>'
        "</tr>"
        for r in diff_doc["by_dataset"]
    ) or '<tr><td colspan="6" class="muted">无配对数据集</td></tr>'

    fam_rows_html = "".join(
        "<tr>"
        f'<td class="col-nowrap">{escape(str(r["family_label"]))}</td>'
        f'<td class="num">{r["paired_count"]}</td>'
        f'<td class="num">{render_score_bar_html(r["base_mean_score_percent"])}</td>'
        f'<td class="num">{render_score_bar_html(r["head_mean_score_percent"])}</td>'
        f'<td class="num">{render_delta_bar_html(r["delta_mean_score_percent"])}</td>'
        f'<td class="num"><span class="badge pass">+{r["improved"]}</span> <span class="badge fail">-{r["regressed"]}</span></td>'
        "</tr>"
        for r in (diff_doc.get("by_family") or ())
    ) or '<tr><td colspan="6" class="muted">无配对题型</td></tr>'

    cutoff_info = diff_doc.get("cutoff") or {}
    cutoff_k = cutoff_info.get("base", base.get("primary_cutoff", 50))

    dir_label_map = {"regressed": "退化", "improved": "修复", "shifted": "错因转移"}
    tr_rows_html = "".join(
        "<tr>"
        f'<td class="col-nowrap"><span class="badge {failure_tone(tr["from_code"])}">{escape(tr["from_label"])}</span></td>'
        '<td class="col-nowrap muted">→</td>'
        f'<td class="col-nowrap"><span class="badge {failure_tone(tr["to_code"])}">{escape(tr["to_label"])}</span></td>'
        f'<td class="num"><strong>{tr["count"]}</strong></td>'
        f'<td class="col-nowrap"><span class="badge {"fail" if tr["direction"]=="regressed" else ("pass" if tr["direction"]=="improved" else "neutral")}">{escape(dir_label_map.get(tr["direction"], tr["direction"]))}</span></td>'
        "</tr>"
        for tr in diff_doc["root_cause_transitions"]
    ) or '<tr><td colspan="5" class="muted">配对题目中无根因迁移。</td></tr>'

    base_mem_task_id = ""
    head_mem_task_id = ""
    if console_tasks and len(console_tasks) >= 2:
        base_mem_task_id = str(console_tasks[0].get("task_id") or "")
        head_mem_task_id = str(console_tasks[1].get("task_id") or "")

    q_rows_parts: list[str] = []
    for idx, q in enumerate(diff_doc["questions"], start=1):
        change = q["change"]
        row_id = f"diff-detail-{idx}"
        change_badge = (
            '<span class="badge fail">退化</span>'
            if change == "regressed"
            else (
                '<span class="badge pass">修复</span>'
                if change == "improved"
                else '<span class="badge neutral">持平</span>'
            )
        )
        head_side_cls = (
            "side-improved"
            if change == "improved"
            else ("side-regressed" if change == "regressed" else "side-base")
        )
        search_blob = f"{q['query_id']} {q['dataset_name']} {q['family_label']} {q['question']}".lower()
        b_lat_parts = []
        if _is_finite_number(q["base"].get("retrieval_ms")):
            b_lat_parts.append(f"检索 {q['base']['retrieval_ms']:.1f}ms")
        if _is_finite_number(q["base"].get("user_e2e_seconds")):
            b_lat_parts.append(f"E2E {q['base']['user_e2e_seconds']:.2f}s")
        h_lat_parts = []
        if _is_finite_number(q["head"].get("retrieval_ms")):
            h_lat_parts.append(f"检索 {q['head']['retrieval_ms']:.1f}ms")
        if _is_finite_number(q["head"].get("user_e2e_seconds")):
            h_lat_parts.append(f"E2E {q['head']['user_e2e_seconds']:.2f}s")
        b_lat_txt = (" · " + " / ".join(b_lat_parts)) if b_lat_parts else ""
        h_lat_txt = (" · " + " / ".join(h_lat_parts)) if h_lat_parts else ""
        b_ret_html = (
            '<div class="sub-meta" style="margin-top:8px"><strong>召回片段预览（Top 3）</strong></div><pre>'
            + escape("\n---\n".join(q["base"].get("retrieved_preview") or ()))
            + "</pre>"
            if q["base"].get("retrieved_preview")
            else ""
        )
        h_ret_html = (
            '<div class="sub-meta" style="margin-top:8px"><strong>召回片段预览（Top 3）</strong></div><pre>'
            + escape("\n---\n".join(q["head"].get("retrieved_preview") or ()))
            + "</pre>"
            if q["head"].get("retrieved_preview")
            else ""
        )
        hid_val = str(q.get("history_id") or "")
        qid_enc = escape(quote(str(q["query_id"]), safe=""))
        hid_enc = escape(quote(hid_val, safe=""))
        b_mem_link = (
            f' <a class="chip" style="float:right;font-size:.74rem;padding:2px 8px;text-decoration:none" '
            f'href="/#/storage?task={escape(quote(base_mem_task_id, safe=""))}&amp;history={hid_enc}&amp;query={qid_enc}" '
            f'target="_blank" rel="noopener noreferrer">查看样本记忆 ↗</a>'
            if (base_mem_task_id and hid_val)
            else ""
        )
        h_mem_link = (
            f' <a class="chip" style="float:right;font-size:.74rem;padding:2px 8px;text-decoration:none" '
            f'href="/#/storage?task={escape(quote(head_mem_task_id, safe=""))}&amp;history={hid_enc}&amp;query={qid_enc}" '
            f'target="_blank" rel="noopener noreferrer">查看样本记忆 ↗</a>'
            if (head_mem_task_id and hid_val)
            else ""
        )
        q_rows_parts.append(
            f'<tr class="q-row" data-qid="{escape(q["query_id"])}" data-change="{escape(change)}" data-ds="{escape(q["source_id"])}" '
            f'data-search="{escape(search_blob)}" data-target="{row_id}">'
            f'<td class="col-nowrap">{change_badge}</td>'
            f'<td class="col-nowrap"><code>{escape(q["query_id"])}</code></td>'
            f'<td class="col-nowrap">{escape(q["dataset_name"])}</td>'
            f'<td class="col-nowrap">{escape(q["family_label"])}</td>'
            f'<td class="col-nowrap">{_score_badge_html(q["base"])} <span class="badge {failure_tone(q["base"]["diag_code"])}">{escape(q["base"]["diag_label"])}</span></td>'
            f'<td class="col-nowrap">{_score_badge_html(q["head"])} <span class="badge {failure_tone(q["head"]["diag_code"])}">{escape(q["head"]["diag_label"])}</span></td>'
            f'<td class="num"><strong>{q["delta_score"]:+.3f}</strong></td>'
            f"</tr>"
            f'<tr id="{row_id}" class="detail-row" hidden><td colspan="7">'
            f'<div class="detail-box">'
            f'<div class="kv-grid">'
            f'<div class="kv-row"><div class="kv-k">题干</div><div class="kv-v">{escape(q["question"] or "—")}</div></div>'
            f'<div class="kv-row"><div class="kv-k">标准答案</div><div class="kv-v"><strong>{escape(" / ".join(str(x) for x in q["reference_answers"]) or "—")}</strong></div></div>'
            f"</div>"
            f'<div class="cmp-cols">'
            f'<div class="cmp-card side-base"><h4>Base · {escape(base["label"])}{b_mem_link}</h4>'
            f'<div class="sub-meta">证据命中：{escape(q["base"]["evidence_hit"])} · 根因：{escape(q["base"]["diag_reason"] or q["base"]["diag_label"])}{escape(b_lat_txt)}</div>'
            f'<pre>{escape(q["base"]["model_answer"] or "（无作答文本）")}</pre>{b_ret_html}</div>'
            f'<div class="cmp-card {head_side_cls}"><h4>Head · {escape(head["label"])}{h_mem_link}</h4>'
            f'<div class="sub-meta">证据命中：{escape(q["head"]["evidence_hit"])} · 根因：{escape(q["head"]["diag_reason"] or q["head"]["diag_label"])}{escape(h_lat_txt)}</div>'
            f'<pre>{escape(q["head"]["model_answer"] or "（无作答文本）")}</pre>{h_ret_html}</div>'
            f"</div></div></td></tr>"
        )

    unpaired = diff_doc.get("unpaired") or {}
    unpaired_html_rows: list[str] = []
    for bucket_label, key in (
        ("仅 Base 完成", "base_only"),
        ("仅 Head 完成", "head_only"),
        ("双边均未完成", "both_incomplete"),
    ):
        for item in unpaired.get(key) or ():
            if not isinstance(item, Mapping):
                continue
            base_st = item.get("base_status") or (item.get("base") or {}).get("status") or "—"
            head_st = item.get("head_status") or (item.get("head") or {}).get("status") or "—"
            unpaired_html_rows.append(
                "<tr>"
                f'<td class="col-nowrap"><span class="badge neutral">{escape(bucket_label)}</span></td>'
                f'<td class="col-nowrap"><code>{escape(str(item.get("query_id") or ""))}</code></td>'
                f'<td class="col-nowrap">{escape(str(item.get("dataset_name") or item.get("source_id") or ""))}</td>'
                f'<td class="col-nowrap">{escape(str(base_st))}</td>'
                f'<td class="col-nowrap">{escape(str(head_st))}</td>'
                "</tr>"
            )
    unpaired_section_html = (
        f'<details><summary>'
        f"未进入配对交集的单边/未完成题目隔离清单（共 {len(unpaired_html_rows)} 题，点击展开）</summary>"
        '<div class="scroll" style="margin-top:10px"><table><thead><tr>'
        '<th class="col-nowrap">隔离分组</th><th class="col-nowrap">题目 ID</th>'
        '<th class="col-nowrap">数据集</th><th class="col-nowrap">Base 状态</th>'
        '<th class="col-nowrap">Head 状态</th></tr></thead><tbody>'
        + "".join(unpaired_html_rows)
        + "</tbody></table></div></details>"
        if unpaired_html_rows
        else ""
    )

    outcome_bar_html = render_stacked_bar_html(
        [
            {"label": "修复 (Improved)", "value": ps["improved_count"], "color": "var(--pass-bar)"},
            {"label": "持平 (Unchanged)", "value": ps["unchanged_count"], "color": "var(--line-strong)"},
            {"label": "退化 (Regressed)", "value": ps["regressed_count"], "color": "var(--fail-bar)"},
        ],
        title="配对题胜负分布",
        subtitle=f"共同配对 {ps['paired_count']} 题 · 净胜 {ps['net_wins']:+d} 题",
    )

    delta_val = ps["delta_mean_score_percent"]
    delta_val_cls = (
        "val-pass"
        if _is_finite_number(delta_val) and float(delta_val) > 1e-6
        else ("val-fail" if _is_finite_number(delta_val) and float(delta_val) < -1e-6 else "val-accent")
    )
    lat_cmp = diff_doc.get("latency_comparison") or {}
    lat_section_html = ""
    if lat_cmp:
        lw = lat_cmp.get("write") or {}
        lr = lat_cmp.get("retrieval_paired_net_ms") or {}
        lr_cold = lat_cmp.get("retrieval_paired_both_cold_ms") or {}
        lr_warm = lat_cmp.get("retrieval_paired_both_warm_ms") or {}
        ll = lat_cmp.get("retrieval_paired_local_ms") or {}
        le = lat_cmp.get("user_e2e_paired_seconds") or {}
        le_cold = lat_cmp.get("user_e2e_paired_both_cold_seconds") or {}
        cache_cmp = lat_cmp.get("cache_comparability") or {}
        lat_rows = [
            (
                "写入单轮接口返回（ms/turn）",
                "—",
                f"{_fmt_num(lw.get('base_ack_p50_ms'), digits=1)} / {_fmt_num(lw.get('base_ack_p95_ms'), digits=1)}",
                f"{_fmt_num(lw.get('head_ack_p50_ms'), digits=1)} / {_fmt_num(lw.get('head_ack_p95_ms'), digits=1)}",
                lw.get("delta_ack_p95_pct"),
            ),
            (
                "写入端到端均摊（含异步排空，ms/turn）",
                "—",
                _fmt_num(lw.get("base_effective_mean_ms"), digits=1),
                _fmt_num(lw.get("head_effective_mean_ms"), digits=1),
                lw.get("delta_effective_mean_pct"),
            ),
            (
                "配对检索净耗时 P50 / P95（ms，混合）",
                str(lr.get("paired_count", 0)),
                f"{_fmt_num((lr.get('base') or {}).get('p50'), digits=1)} / {_fmt_num((lr.get('base') or {}).get('p95'), digits=1)}",
                f"{_fmt_num((lr.get('head') or {}).get('p50'), digits=1)} / {_fmt_num((lr.get('head') or {}).get('p95'), digits=1)}",
                lr.get("delta_p95_pct"),
            ),
        ]
        if (lr_cold.get("paired_count") or 0) > 0:
            lat_rows.append(
                (
                    "配对检索净耗时 P50 / P95（ms，双冷）",
                    str(lr_cold.get("paired_count", 0)),
                    f"{_fmt_num((lr_cold.get('base') or {}).get('p50'), digits=1)} / {_fmt_num((lr_cold.get('base') or {}).get('p95'), digits=1)}",
                    f"{_fmt_num((lr_cold.get('head') or {}).get('p50'), digits=1)} / {_fmt_num((lr_cold.get('head') or {}).get('p95'), digits=1)}",
                    lr_cold.get("delta_p95_pct"),
                )
            )
        if (lr_warm.get("paired_count") or 0) > 0:
            lat_rows.append(
                (
                    "配对检索净耗时 P50 / P95（ms，双暖）",
                    str(lr_warm.get("paired_count", 0)),
                    f"{_fmt_num((lr_warm.get('base') or {}).get('p50'), digits=1)} / {_fmt_num((lr_warm.get('base') or {}).get('p95'), digits=1)}",
                    f"{_fmt_num((lr_warm.get('head') or {}).get('p50'), digits=1)} / {_fmt_num((lr_warm.get('head') or {}).get('p95'), digits=1)}",
                    lr_warm.get("delta_p95_pct"),
                )
            )
        lat_rows.extend([
            (
                "配对检索本地引擎 P50 / P95（ms）",
                str(ll.get("paired_count", 0)),
                f"{_fmt_num((ll.get('base') or {}).get('p50'), digits=1)} / {_fmt_num((ll.get('base') or {}).get('p95'), digits=1)}",
                f"{_fmt_num((ll.get('head') or {}).get('p50'), digits=1)} / {_fmt_num((ll.get('head') or {}).get('p95'), digits=1)}",
                ll.get("delta_p95_pct"),
            ),
            (
                "配对用户侧 E2E P50 / P95（s，不含判分）",
                str(le.get("paired_count", 0)),
                f"{_fmt_num((le.get('base') or {}).get('p50'), digits=2)} / {_fmt_num((le.get('base') or {}).get('p95'), digits=2)}",
                f"{_fmt_num((le.get('head') or {}).get('p50'), digits=2)} / {_fmt_num((le.get('head') or {}).get('p95'), digits=2)}",
                le.get("delta_p95_pct"),
            ),
        ])
        if (le_cold.get("paired_count") or 0) > 0:
            lat_rows.append(
                (
                    "配对用户侧 E2E P50 / P95（s，双冷无缓存）",
                    str(le_cold.get("paired_count", 0)),
                    f"{_fmt_num((le_cold.get('base') or {}).get('p50'), digits=2)} / {_fmt_num((le_cold.get('base') or {}).get('p95'), digits=2)}",
                    f"{_fmt_num((le_cold.get('head') or {}).get('p50'), digits=2)} / {_fmt_num((le_cold.get('head') or {}).get('p95'), digits=2)}",
                    le_cold.get("delta_p95_pct"),
                )
            )
        lat_tr = "".join(
            f'<tr><td class="col-nowrap"><strong>{escape(lbl)}</strong></td>'
            f'<td class="num">{escape(cnt)}</td>'
            f'<td class="num">{escape(b_txt)}</td>'
            f'<td class="num">{escape(h_txt)}</td>'
            f'<td class="num">{render_delta_bar_html(pct, max_abs=50.0, lower_is_better=True, unit="%", digits=1)}</td></tr>'
            for lbl, cnt, b_txt, h_txt, pct in lat_rows
        )
        lat_basis_note = _fmt_latency_gate_basis_note(lat_cmp)
        lat_basis_html = (
            f'<p class="note">{escape(lat_basis_note)}</p>'
            if lat_basis_note
            else ""
        )
        cache_warn_html = (
            '<div class="warn-banner" style="margin:8px 0">'
            f'<strong>时延不可直接对比（<code>{escape(str(cache_cmp.get("status") or "not_comparable_due_to_cache"))}</code>）</strong>'
            f'<div>{escape(str(cache_cmp.get("message") or ""))}</div>'
            '</div>'
            if isinstance(cache_cmp, Mapping) and not cache_cmp.get("comparable", True)
            else ""
        )
        lat_section_html = (
            '<h2>配对时延对比（下降为绿 / 上升为红）</h2>'
            f'{cache_warn_html}'
            f'{lat_basis_html}'
            '<div class="scroll"><table><thead><tr>'
            '<th class="col-nowrap">时延指标</th><th class="num">配对样本</th>'
            '<th class="num">Base (P50 / P95)</th><th class="num">Head (P50 / P95)</th>'
            '<th class="num">P95 变化</th>'
            f'</tr></thead><tbody>{lat_tr}</tbody></table></div>'
        )

    task_links_html = ""
    if console_tasks:
        parts = [
            f'<p class="meta">{escape(str(t.get("role") or ""))} · '
            f'<a href="{escape(str(t.get("report_href") or "#"))}">{escape(str(t.get("name") or ""))}'
            + (f' · <code>{escape(str(t["id"]))}</code>' if t.get("id") else "")
            + "</a></p>"
            for t in console_tasks
        ]
        if comparison_href:
            parts.append(
                f'<p class="meta"><a href="{escape(comparison_href)}">切换至横向汇总对比（含全部阶段与缓存总表）↗</a></p>'
            )
        task_links_html = "".join(parts)

    breadcrumbs_items: list[tuple[str, str | None]] = (
        [(back_label or "任务管理", back_href or "/#/tasks"), ("同题配对 Diff", None)]
        if (console_tasks or back_href)
        else [("评测报告", None), ("同题配对 Diff", None)]
    )
    topbar_html = render_topbar_html(
        breadcrumbs=breadcrumbs_items,
        badges=[
            ("PASS" if gate["passed"] else "REGRESSION", "pass" if gate["passed"] else "fail"),
            (f"Top {cutoff_k}", "info"),
            (f"配对 {ps['paired_count']} 题", "neutral"),
        ],
    )

    footer_extra_parts: list[str] = []
    if console_tasks or back_href:
        footer_extra_parts.append(
            f'<a href="{escape(back_href or "/#/tasks")}">返回{escape(back_label or "任务管理")}</a>'
        )
    if comparison_href:
        footer_extra_parts.append(f'<a href="{escape(comparison_href)}">横向汇总对比</a>')
    if export_base_href:
        base_exp = export_base_href.rstrip("/")
        footer_extra_parts.append(f'<a href="{escape(base_exp)}/daily_diff.json">数据文件 (JSON)</a>')
        footer_extra_parts.append(f'<a href="{escape(base_exp)}/daily_diff.md">Markdown 版本</a>')
    footer_extra_html = (
        " <span>·</span> " + " <span>·</span> ".join(footer_extra_parts)
        if footer_extra_parts
        else ""
    )

    wall_delta = diff_doc["cost_comparison"]["total_wall_seconds"]["delta"]
    wall_delta_cls = (
        "val-pass"
        if _is_finite_number(wall_delta) and float(wall_delta) < -1e-6
        else ("val-fail" if _is_finite_number(wall_delta) and float(wall_delta) > 1e-6 else "val-accent")
    )
    wall_delta_txt = (
        f"{float(wall_delta):+.1f}"
        if _is_finite_number(wall_delta)
        else "—"
    )
    tok_delta = diff_doc["cost_comparison"]["llm_total_tokens"]["delta"]
    tok_delta_cls = (
        "val-pass"
        if _is_finite_number(tok_delta) and float(tok_delta) < -1e-6
        else ("val-fail" if _is_finite_number(tok_delta) and float(tok_delta) > 1e-6 else "val-accent")
    )
    tok_delta_txt = (
        f"{int(round(float(tok_delta))):+,}"
        if _is_finite_number(tok_delta)
        else "—"
    )
    changed_count = ps["regressed_count"] + ps["improved_count"]
    cfg_diff = diff_doc.get("config_diff") or {}
    cfg_changes = cfg_diff.get("changes") or []
    cfg_diff_html = ""
    if cfg_changes or cfg_diff.get("judge_changed"):
        judge_warn_html = (
            f'<p style="margin:0 0 8px;color:var(--warn-ink,#b45309);font-weight:600">'
            f'注意：Judge 判分模型发生变化（<code>{escape(str(cfg_diff.get("base_judge_model") or ""))}</code> → '
            f'<code>{escape(str(cfg_diff.get("head_judge_model") or ""))}</code>），请谨慎区分系统改动与判分口径差异。</p>'
            if cfg_diff.get("judge_changed")
            else ""
        )
        cfg_rows_html = "".join(
            f'<tr><td><code>{escape(str(c["path"]))}</code></td><td>{escape(str(c["kind"]))}</td>'
            f'<td><code>{escape(json.dumps(c.get("base"), ensure_ascii=False))}</code></td>'
            f'<td><code>{escape(json.dumps(c.get("head"), ensure_ascii=False))}</code></td></tr>'
            for c in cfg_changes[:40]
        )
        cfg_trunc_note = (
            f'<p class="note">仅展示前 40 项，共 {len(cfg_changes)} 项变更（完整差异见 daily_diff.json）。</p>'
            if len(cfg_changes) > 40
            else ""
        )
        cfg_diff_html = (
            f'<details id="sec-cfg-diff" style="margin:12px 0" {"open" if len(cfg_changes) <= 8 else ""}>'
            f'<summary><strong>配置与模型差异（Config Diff · 共 {len(cfg_changes)} 项变更）</strong></summary>'
            f'<div style="margin-top:8px">{judge_warn_html}{cfg_trunc_note}'
            f'<div class="scroll"><table><thead><tr><th>配置路径</th><th>变更</th><th>Base</th><th>Head</th></tr></thead>'
            f'<tbody>{cfg_rows_html}</tbody></table></div></div></details>'
        )
    reeval_btn_html = (
        '<button type="button" class="chip" id="diff-reeval-btn" style="margin-left:auto" '
        'title="带着当前筛选出的题目 ID 跳转发起定向复测">用当前筛选题发起定向复测 →</button>'
        if (console_tasks or back_href)
        else ""
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>同题配对 Diff · {escape(base["label"])} vs {escape(head["label"])}</title>
{THEME_INIT_SCRIPT}
<style>
{REPORT_THEME_CSS}
</style>
</head>
<body>
{topbar_html}
<main>
<header class="page-head">
  <div class="eyebrow">同题配对归因 Diff 报告</div>
  <h1>{escape(base["label"])} → {escape(head["label"])}</h1>
  {task_links_html}
  <p class="meta">Base：{escape(base["run_date"])} (<code>{escape(base["commit"] or "—")}</code>) · Head：{escape(head["run_date"])} (<code>{escape(head["commit"] or "—")}</code>) · Top {escape(str(cutoff_k))} · 共同配对 {ps["paired_count"]} 题（Base 独有 {ps["unpaired_base_only_count"]} · Head 独有 {ps["unpaired_head_only_count"]}）</p>
  <nav>
    {'<a href="#sec-lat">时延门禁对比</a>' if lat_section_html else ''}
    <a href="#sec-ds">1. 分数据集与题型</a>
    <a href="#sec-rc">2. 根因迁移矩阵</a>
    <a href="#sec-q">3. 逐题配对明细</a>
  </nav>
</header>
<div class="{banner_cls}"><strong>{escape(banner_title)}</strong>{banner_body}</div>
{cfg_diff_html}
<div class="cards">
  <div class="card"><div class="label">配对综合均分变化</div><div class="val {delta_val_cls}">{escape(_fmt_pct(delta_val, signed=True))}</div><div class="sub">{escape(_fmt_pct(ps["base_mean_score_percent"]))} → {escape(_fmt_pct(ps["head_mean_score_percent"]))}（{ps["paired_count"]} 题）</div></div>
  <div class="card"><div class="label">修复 / 退化题数</div><div class="val"><span style="color:var(--pass-ink)">+{ps["improved_count"]}</span> / <span style="color:var(--fail-ink)">-{ps["regressed_count"]}</span></div><div class="sub">净胜 {ps["net_wins"]:+d} 题 · 持平 {ps["unchanged_count"]} 题</div></div>
  <div class="card"><div class="label">总耗时变化（秒）</div><div class="val {wall_delta_cls}">{escape(wall_delta_txt)}</div><div class="sub">{escape(_fmt_num(base["total_wall_seconds"], digits=1))} → {escape(_fmt_num(head["total_wall_seconds"], digits=1))}</div></div>
  <div class="card"><div class="label">LLM Token 变化</div><div class="val {tok_delta_cls}">{escape(tok_delta_txt)}</div><div class="sub">{escape(_fmt_num(base["llm_total_tokens"]))} → {escape(_fmt_num(head["llm_total_tokens"]))}</div></div>
</div>
{outcome_bar_html}
<div id="sec-lat">{lat_section_html}</div>
<h2 id="sec-ds">1. 分数据集与分题型配对对比</h2>
<div class="scroll"><table><thead><tr><th class="col-nowrap">数据集</th><th class="num">配对题数</th><th class="num">Base 均分</th><th class="num">Head 均分</th><th class="num">净变化</th><th class="num">修复 / 退化</th></tr></thead><tbody>{ds_rows_html}</tbody></table></div>
<div class="scroll" style="margin-top:12px"><table><thead><tr><th class="col-nowrap">题型</th><th class="num">配对题数</th><th class="num">Base 均分</th><th class="num">Head 均分</th><th class="num">净变化</th><th class="num">修复 / 退化</th></tr></thead><tbody>{fam_rows_html}</tbody></table></div>
<h2 id="sec-rc">2. 根因迁移矩阵</h2>
<div class="scroll"><table><thead><tr><th class="col-nowrap">Base 根因</th><th class="col-nowrap">→</th><th class="col-nowrap">Head 根因</th><th class="num">题数</th><th class="col-nowrap">方向</th></tr></thead><tbody>{tr_rows_html}</tbody></table></div>
<h2 id="sec-q">3. 逐题配对明细（点击任意行展开对比）</h2>
<details id="sec-q-box" class="diff-collapse-box">
  <summary>展开逐题配对明细（变化 {changed_count} 题 · 修复 +{ps["improved_count"]} / 退化 -{ps["regressed_count"]} · 共 {ps["paired_count"]} 题）</summary>
  <div style="margin-top:10px">
    <div class="toolbar" id="diff-toolbar">
      <button type="button" class="chip active" data-filter="changed">仅变化题 ({changed_count})</button>
      <button type="button" class="chip" data-filter="regressed">仅退化 ({ps["regressed_count"]})</button>
      <button type="button" class="chip" data-filter="improved">仅修复 ({ps["improved_count"]})</button>
      <button type="button" class="chip" data-filter="all">全部配对题 ({ps["paired_count"]})</button>
      <select id="diff-ds" class="filter-select" aria-label="按数据集筛选"><option value="">全部数据集</option>{"".join(f'<option value="{escape(str(r["source_id"]))}">{escape(str(r["dataset_name"]))} ({r["paired_count"]})</option>' for r in diff_doc["by_dataset"])}</select>
      <input id="diff-search" class="filter-input" type="search" placeholder="搜索题目 ID 或题干…">
      {reeval_btn_html}
    </div>
    <div class="scroll"><table id="diff-table"><thead><tr><th class="col-nowrap">变化</th><th class="col-nowrap">题目 ID</th><th class="col-nowrap">数据集</th><th class="col-nowrap">题型</th><th class="col-nowrap">Base 结果与根因</th><th class="col-nowrap">Head 结果与根因</th><th class="num">分差</th></tr></thead><tbody>{"".join(q_rows_parts)}</tbody></table></div>
    <div class="q-pager" id="diff-pager">
      <span id="diff-pager-info"></span>
      <div class="q-pager-controls">
        <label for="diff-page-size">每页</label>
        <select id="diff-page-size" class="filter-select" aria-label="每页显示条数">
          <option value="25" selected>25 条</option>
          <option value="50">50 条</option>
          <option value="100">100 条</option>
          <option value="0">全部</option>
        </select>
        <button type="button" class="chip" id="diff-prev-page">上一页</button>
        <button type="button" class="chip" id="diff-next-page">下一页</button>
      </div>
    </div>
  </div>
</details>
{unpaired_section_html}
<footer>
  <span>生成时间：{escape(diff_doc["generated_at"])}</span>
  <span>·</span>
  <span>校验码：<code>{escape(str(diff_doc.get("diff_content_sha256", ""))[:12])}</code></span>{footer_extra_html}
</footer>
</main>
{THEME_TOGGLE_SCRIPT}
<script>
(function(){{
  var tbl = document.getElementById('diff-table');
  var tbody = tbl ? tbl.querySelector('tbody') : null;
  var pager = document.getElementById('diff-pager');
  var pInfo = document.getElementById('diff-pager-info');
  var pSel = document.getElementById('diff-page-size');
  var pPrev = document.getElementById('diff-prev-page');
  var pNext = document.getElementById('diff-next-page');
  var mode = 'changed', ds = '', q = '', page = 1, pageSize = 25;
  var navQ = document.querySelector('nav a[href="#sec-q"]');
  if (navQ) navQ.addEventListener('click', function(){{ var box = document.getElementById('sec-q-box'); if (box) box.open = true; }});
  function apply(){{
    var matched = [];
    tbl.querySelectorAll('tr.q-row').forEach(function(r){{
      var ch = r.getAttribute('data-change');
      var ok = (mode === 'all') || (mode === 'changed' && ch !== 'unchanged') || (mode === ch);
      if (ok && ds && r.getAttribute('data-ds') !== ds) ok = false;
      if (ok && q && (r.getAttribute('data-search') || '').indexOf(q) === -1) ok = false;
      if (ok) {{
        matched.push(r);
      }} else {{
        r.hidden = true;
        var d = document.getElementById(r.getAttribute('data-target'));
        if (d) {{ d.hidden = true; r.classList.remove('is-open'); }}
      }}
    }});
    var total = matched.length;
    var pages = pageSize > 0 ? Math.max(1, Math.ceil(total / pageSize)) : 1;
    if (page > pages) page = pages;
    if (page < 1) page = 1;
    var start = pageSize > 0 ? (page - 1) * pageSize : 0;
    var end = pageSize > 0 ? start + pageSize : total;
    matched.forEach(function(r, idx){{
      var inPage = idx >= start && idx < end;
      r.hidden = !inPage;
      if (!inPage) {{
        var d = document.getElementById(r.getAttribute('data-target'));
        if (d) {{ d.hidden = true; r.classList.remove('is-open'); }}
      }}
    }});
    var emptyRow = tbody.querySelector('tr.empty-filter-row');
    if (!emptyRow) {{
      emptyRow = document.createElement('tr');
      emptyRow.className = 'empty-filter-row';
      emptyRow.innerHTML = '<td colspan="7"></td>';
      tbody.appendChild(emptyRow);
    }}
    if (total === 0) {{
      emptyRow.querySelector('td').textContent = (mode === 'changed' && !ds && !q)
        ? '两轮配对题目分数无变化，可切换「全部配对题」查看全部明细。'
        : '当前筛选条件下无匹配题目，请调整筛选条件。';
      emptyRow.hidden = false;
    }} else {{
      emptyRow.hidden = true;
    }}
    if (pager) pager.style.display = (tbl.querySelectorAll('tr.q-row').length <= 25 && total <= 25) ? 'none' : 'flex';
    if (pInfo) {{
      var lo = total ? start + 1 : 0;
      var hi = Math.min(total, end);
      pInfo.textContent = '显示第 ' + lo + '–' + hi + ' 条 / 共 ' + total + ' 条匹配（第 ' + page + ' / ' + pages + ' 页）';
    }}
    if (pPrev) pPrev.disabled = page <= 1;
    if (pNext) pNext.disabled = page >= pages;
    var reBtn = document.getElementById('diff-reeval-btn');
    if (reBtn) {{
      var seenQ = {{}};
      var uniqQ = [];
      matched.forEach(function(r){{
        var q = (r.getAttribute('data-qid') || '').trim();
        if (q && !seenQ[q]) {{ seenQ[q] = true; uniqQ.push(q); }}
      }});
      reBtn.disabled = uniqQ.length === 0;
      reBtn.textContent = uniqQ.length > 100
        ? ('用当前筛选的前 100 / ' + uniqQ.length + ' 题发起定向复测 →')
        : ('用当前筛选的 ' + uniqQ.length + ' 题发起定向复测 →');
      reBtn.dataset.qids = uniqQ.slice(0, 100).join(',');
    }}
  }}
  tbl.addEventListener('click', function(e){{
    var r = e.target.closest('tr.q-row');
    if (!r) return;
    var d = document.getElementById(r.getAttribute('data-target'));
    if (d) {{
      d.hidden = !d.hidden;
      r.classList.toggle('is-open', !d.hidden);
    }}
  }});
  document.getElementById('diff-toolbar').addEventListener('click', function(e){{
    var c = e.target.closest('button.chip');
    if (!c) return;
    if (c.id === 'diff-reeval-btn') {{
      var qids = c.dataset.qids || '';
      if (qids) window.open('/#/launch?query_ids=' + encodeURIComponent(qids), '_blank', 'noopener,noreferrer');
      return;
    }}
    mode = c.getAttribute('data-filter');
    page = 1;
    document.querySelectorAll('#diff-toolbar .chip').forEach(function(x){{ x.classList.toggle('active', x === c); }});
    apply();
  }});
  document.getElementById('diff-ds').addEventListener('change', function(){{ ds = this.value; page = 1; apply(); }});
  document.getElementById('diff-search').addEventListener('input', function(){{ q = this.value.trim().toLowerCase(); page = 1; apply(); }});
  if (pSel) pSel.addEventListener('change', function(){{ pageSize = parseInt(pSel.value, 10) || 0; page = 1; apply(); }});
  if (pPrev) pPrev.addEventListener('click', function(){{ if (page > 1) {{ page -= 1; apply(); }} }});
  if (pNext) pNext.addEventListener('click', function(){{ page += 1; apply(); }});
  apply();
}})();
</script>
</body></html>
"""


def write_daily_diff(
    diff_doc: Mapping[str, Any],
    out_dir: str | Path,
    *,
    stem: str = "daily-diff",
) -> dict[str, str]:
    root = Path(out_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    json_path = root / f"{stem}.json"
    md_path = root / f"{stem}.md"
    html_path = root / f"{stem}.html"
    _atomic_write_text(
        json_path,
        json.dumps(
            _sanitize_json_value(diff_doc),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        + "\n",
    )
    _atomic_write_text(md_path, render_daily_diff_markdown(diff_doc))
    _atomic_write_text(html_path, render_daily_diff_html(diff_doc))
    return {
        "json_path": str(json_path),
        "markdown_path": str(md_path),
        "html_path": str(html_path),
    }
