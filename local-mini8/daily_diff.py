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
from zoneinfo import ZoneInfo

from failure_diagnosis import failure_label, failure_tone

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
REPORT_JSON_NAME = "daily_eval_report.json"

DATASET_LABELS = {
    "longmemeval": "LongMemEval",
    "locomo_refined": "LoCoMo Refined",
    "personamem": "PersonaMem v2",
    "beam": "BEAM",
    "evermembench": "EverMemBench",
    "halumem": "HaluMem",
    "perltqa_zh": "PerLTQA (ZH)",
    "timlmembench_zh": "TiMLMemBench (ZH)",
    "lifebench_zh": "LifeBench (ZH)",
    "groupmembench": "GroupMemBench",
}

FAMILY_LABELS = {
    "single_fact_recall": "单事实召回",
    "multi_hop_synthesis": "多事实综合",
    "knowledge_update": "知识更新",
    "temporal_reasoning": "时序推理",
    "preference_personalization": "偏好与个性化",
    "abstention": "拒答（信息不足）",
    "summarization": "摘要总结",
    "contradiction_resolution": "矛盾消解",
    "event_ordering": "事件排序",
    "instruction_following": "指令遵循",
}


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


def _question_side_summary(q: Mapping[str, Any] | None) -> dict[str, Any]:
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
            "error": "missing",
        }
    diag = q.get("diagnosis") if isinstance(q.get("diagnosis"), Mapping) else {}
    code = str(diag.get("code") or ("passed" if q.get("passed") is True else ""))
    label = str(diag.get("label") or (failure_label(code) if code else "—"))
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
        "error": str(q.get("error") or "") or None,
    }


def diff_runs(
    base_run: str | Path,
    head_run: str | Path,
    *,
    cutoff: int | None = None,
    max_score_drop_pct: float | None = 2.0,
    max_regressed_count: int | None = None,
    max_root_cause_spike: int | None = None,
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

        b_side = _question_side_summary(bq)
        h_side = _question_side_summary(hq)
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

    doc: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "cutoff": {"base": base_k, "head": head_k},
        "base": base_meta,
        "head": head_meta,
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
        "regression_gate": {
            "passed": len(triggered_rules) == 0,
            "triggered": len(triggered_rules) > 0,
            "triggered_rules": triggered_rules,
            "thresholds": {
                "max_score_drop_pct": max_score_drop_pct,
                "max_regressed_count": max_regressed_count,
                "max_root_cause_spike": max_root_cause_spike,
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


def _delta_badge_html(delta_pct: Any) -> str:
    if not _is_finite_number(delta_pct):
        return '<span class="badge neutral">—</span>'
    v = float(delta_pct)
    cls = "pass" if v > 1e-6 else ("fail" if v < -1e-6 else "neutral")
    return f'<span class="badge {cls}">{_fmt_pct(v, signed=True)}</span>'


def render_daily_diff_html(diff_doc: Mapping[str, Any]) -> str:
    base = diff_doc["base"]
    head = diff_doc["head"]
    ps = diff_doc["paired_summary"]
    gate = diff_doc["regression_gate"]

    banner_cls = "gate-pass" if gate["passed"] else "gate-fail"
    banner_title = "回归门禁通过（PASS）" if gate["passed"] else "检测到指标退化（REGRESSION ALERT）"
    rule_items = "".join(
        f"<li><strong>{escape(str(r['rule']))}</strong>：{escape(str(r['message']))}</li>"
        for r in gate["triggered_rules"]
    )
    banner_body = f"<ul>{rule_items}</ul>" if rule_items else "<p>配对指标均在设定阈值范围内。</p>"

    ds_rows_html = "".join(
        "<tr>"
        f"<td class='col-nowrap'>{escape(r['dataset_name'])}</td>"
        f"<td class='num'>{r['paired_count']}</td>"
        f"<td class='num'>{escape(_fmt_pct(r['base_mean_score_percent']))}</td>"
        f"<td class='num'>{escape(_fmt_pct(r['head_mean_score_percent']))}</td>"
        f"<td class='num'>{_delta_badge_html(r['delta_mean_score_percent'])}</td>"
        f"<td class='num'><span class='badge pass'>+{r['improved']}</span> <span class='badge fail'>-{r['regressed']}</span></td>"
        "</tr>"
        for r in diff_doc["by_dataset"]
    )

    fam_rows_html = "".join(
        "<tr>"
        f'<td class="col-nowrap">{escape(str(r["family_label"]))}</td>'
        f'<td class="num">{r["paired_count"]}</td>'
        f'<td class="num">{escape(_fmt_pct(r["base_mean_score_percent"]))}</td>'
        f'<td class="num">{escape(_fmt_pct(r["head_mean_score_percent"]))}</td>'
        f'<td class="num">{_delta_badge_html(r["delta_mean_score_percent"])}</td>'
        f'<td class="num">+{r["improved"]} / -{r["regressed"]}</td>'
        "</tr>"
        for r in (diff_doc.get("by_family") or ())
    ) or '<tr><td colspan="6" class="muted">无配对题型</td></tr>'

    cutoff_info = diff_doc.get("cutoff") or {}
    cutoff_k = cutoff_info.get("base", base.get("primary_cutoff", 50))

    tr_rows_html = "".join(
        "<tr>"
        f"<td class='col-nowrap'><span class='badge {failure_tone(tr['from_code'])}'>{escape(tr['from_label'])}</span></td>"
        "<td class='col-nowrap'>→</td>"
        f"<td class='col-nowrap'><span class='badge {failure_tone(tr['to_code'])}'>{escape(tr['to_label'])}</span></td>"
        f"<td class='num'>{tr['count']}</td>"
        f"<td class='col-nowrap'><span class='badge {'fail' if tr['direction']=='regressed' else ('pass' if tr['direction']=='improved' else 'neutral')}'>{escape(tr['direction'])}</span></td>"
        "</tr>"
        for tr in diff_doc["root_cause_transitions"]
    ) or "<tr><td colspan='5' class='muted'>配对题目中无根因迁移。</td></tr>"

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
        search_blob = f"{q['query_id']} {q['dataset_name']} {q['family_label']} {q['question']}".lower()
        q_rows_parts.append(
            f'<tr class="q-row" data-change="{escape(change)}" data-ds="{escape(q["source_id"])}" '
            f'data-search="{escape(search_blob)}" data-target="{row_id}">'
            f'<td class="col-nowrap">{change_badge}</td>'
            f'<td class="col-nowrap"><code>{escape(q["query_id"])}</code></td>'
            f'<td class="col-nowrap">{escape(q["dataset_name"])}</td>'
            f'<td class="col-nowrap">{escape(q["family_label"])}</td>'
            f'<td class="col-nowrap">{_score_badge_html(q["base"])} <span class="badge {failure_tone(q["base"]["diag_code"])}">{escape(q["base"]["diag_label"])}</span></td>'
            f'<td class="col-nowrap">{_score_badge_html(q["head"])} <span class="badge {failure_tone(q["head"]["diag_code"])}">{escape(q["head"]["diag_label"])}</span></td>'
            f'<td class="num">{q["delta_score"]:+.3f}</td>'
            f"</tr>"
            f'<tr id="{row_id}" class="detail-row" hidden><td colspan="7">'
            f'<div class="detail-box">'
            f'<div><strong>题干：</strong>{escape(q["question"] or "—")}</div>'
            f'<div><strong>标准答案：</strong>{escape(" / ".join(str(x) for x in q["reference_answers"]) or "—")}</div>'
            f'<div class="cmp-cols">'
            f'<div class="cmp-card"><h4>Base · {escape(base["label"])}</h4>'
            f'<div class="muted">证据命中：{escape(q["base"]["evidence_hit"])} · 根因：{escape(q["base"]["diag_reason"] or q["base"]["diag_label"])}</div>'
            f'<pre>{escape(q["base"]["model_answer"] or "（无作答文本）")}</pre></div>'
            f'<div class="cmp-card"><h4>Head · {escape(head["label"])}</h4>'
            f'<div class="muted">证据命中：{escape(q["head"]["evidence_hit"])} · 根因：{escape(q["head"]["diag_reason"] or q["head"]["diag_label"])}</div>'
            f'<pre>{escape(q["head"]["model_answer"] or "（无作答文本）")}</pre></div>'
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
        f'<details style="margin-top:18px"><summary style="cursor:pointer;font-weight:700;color:var(--accent)">'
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

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>同题配对 Diff · {escape(base["label"])} vs {escape(head["label"])}</title>
<style>
:root{{--ink:#162d35;--muted:#4d656c;--line:#d2dde0;--accent:#00685c;--bg:#f5f7f6;--card:#f8fbfa}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
main{{max-width:1360px;margin:0 auto;padding:28px clamp(16px,3vw,42px) 52px;background:#fff;box-shadow:0 1px 4px rgba(16,42,50,.06)}}
header{{border-bottom:3px solid var(--accent);padding-bottom:14px;margin-bottom:20px}}
.eyebrow{{font-size:13px;font-weight:600;color:var(--accent)}}
h1{{margin:6px 0 8px;font-size:24px;line-height:1.3}}
h2{{margin:28px 0 10px;font-size:19px;border-left:4px solid var(--accent);padding-left:10px}}
.meta{{color:var(--muted);font-size:13.5px;margin:4px 0}}
.gate-pass{{background:#e9f7ef;border:1px solid #9ad6b5;border-radius:8px;padding:12px 16px;margin:14px 0}}
.gate-fail{{background:#fdecec;border:1px solid #f0a8ab;border-radius:8px;padding:12px 16px;margin:14px 0}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin:16px 0}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}}
.card .label{{font-size:12px;color:var(--muted)}}
.card .val{{font-size:20px;font-weight:700;color:var(--accent);margin:4px 0}}
.card .sub{{font-size:12.5px;color:var(--muted)}}
.scroll{{overflow-x:auto;margin:8px 0 16px}}
table{{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}}
th,td{{border-bottom:1px solid var(--line);padding:7px 9px;text-align:left;vertical-align:middle}}
th{{background:#eaf3f0;white-space:nowrap;font-weight:600}}
th.num,td.num{{text-align:right;white-space:nowrap}}
th.col-nowrap,td.col-nowrap{{white-space:nowrap}}
th.col-sticky,td.col-sticky{{position:sticky;left:0;background:#fff;white-space:nowrap;box-shadow:1px 0 0 var(--line)}}
thead th.col-sticky{{background:#eaf3f0}}
.badge{{display:inline-block;padding:1px 7px;border-radius:4px;font-size:12px;font-weight:600;white-space:nowrap}}
.badge.pass{{background:#e3f5ec;color:#0b6b41}}
.badge.fail{{background:#fdecec;color:#a61d24}}
.badge.warn{{background:#fff3d6;color:#8c5400}}
.badge.neutral{{background:#eef2f4;color:#4d656c}}
.muted{{color:var(--muted);font-size:12.5px}}
.toolbar{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:10px 0}}
.chip{{border:1px solid var(--line);background:#fff;border-radius:999px;padding:4px 11px;font-size:12.5px;cursor:pointer}}
.chip.active{{background:var(--accent);color:#fff;border-color:var(--accent)}}
.filter-input{{border:1px solid var(--line);border-radius:6px;padding:4px 8px;font-size:12.5px;min-width:220px}}
tr.q-row{{cursor:pointer}}
tr.q-row:hover{{background:#f3f9f7}}
.detail-box{{padding:12px 16px;background:#fcfefd;border-bottom:2px solid var(--accent)}}
.cmp-cols{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px;margin-top:10px}}
.cmp-card{{border:1px solid var(--line);border-radius:8px;padding:10px 12px;background:#fff}}
.cmp-card h4{{margin:0 0 6px;font-size:13.5px}}
pre{{margin:6px 0 0;padding:8px 10px;background:#f5f8f9;border:1px solid var(--line);border-radius:6px;white-space:pre-wrap;word-break:break-word;font:12.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;max-height:240px;overflow:auto}}
code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;background:#f0f4f5;padding:1px 4px;border-radius:3px}}
</style>
</head>
<body><main>
<header>
  <div class="eyebrow">同题配对归因 Diff 报告</div>
  <h1>{escape(base["label"])} → {escape(head["label"])}</h1>
  <p class="meta">Base：{escape(base["run_date"])} (<code>{escape(base["commit"] or "—")}</code>) · Head：{escape(head["run_date"])} (<code>{escape(head["commit"] or "—")}</code>) · Top {escape(str(cutoff_k))} · 共同配对 {ps["paired_count"]} 题（Base 独有 {ps["unpaired_base_only_count"]} · Head 独有 {ps["unpaired_head_only_count"]}）</p>
</header>
<div class="{banner_cls}"><strong>{escape(banner_title)}</strong>{banner_body}</div>
<div class="cards">
  <div class="card"><div class="label">配对综合均分变化</div><div class="val">{escape(_fmt_pct(ps["delta_mean_score_percent"], signed=True))}</div><div class="sub">{escape(_fmt_pct(ps["base_mean_score_percent"]))} → {escape(_fmt_pct(ps["head_mean_score_percent"]))}（{ps["paired_count"]} 题）</div></div>
  <div class="card"><div class="label">修复 / 退化题数</div><div class="val">+{ps["improved_count"]} / -{ps["regressed_count"]}</div><div class="sub">净胜 {ps["net_wins"]:+d} 题 · 持平 {ps["unchanged_count"]} 题</div></div>
  <div class="card"><div class="label">总耗时变化（秒）</div><div class="val">{escape(_fmt_num(diff_doc["cost_comparison"]["total_wall_seconds"]["delta"], digits=1))}</div><div class="sub">{escape(_fmt_num(base["total_wall_seconds"], digits=1))} → {escape(_fmt_num(head["total_wall_seconds"], digits=1))}</div></div>
  <div class="card"><div class="label">LLM Token 变化</div><div class="val">{escape(_fmt_num(diff_doc["cost_comparison"]["llm_total_tokens"]["delta"]))}</div><div class="sub">{escape(_fmt_num(base["llm_total_tokens"]))} → {escape(_fmt_num(head["llm_total_tokens"]))}</div></div>
</div>
<h2>1. 分数据集与分题型配对对比</h2>
<div class="scroll"><table><thead><tr><th class="col-nowrap">数据集</th><th class="num">配对题数</th><th class="num">Base 均分</th><th class="num">Head 均分</th><th class="num">净变化</th><th class="num">修复 / 退化</th></tr></thead><tbody>{ds_rows_html}</tbody></table></div>
<div class="scroll" style="margin-top:12px"><table><thead><tr><th class="col-nowrap">题型</th><th class="num">配对题数</th><th class="num">Base 均分</th><th class="num">Head 均分</th><th class="num">净变化</th><th class="num">修复 / 退化</th></tr></thead><tbody>{fam_rows_html}</tbody></table></div>
<h2>2. 根因迁移矩阵</h2>
<div class="scroll"><table><thead><tr><th class="col-nowrap">Base 根因</th><th class="col-nowrap">→</th><th class="col-nowrap">Head 根因</th><th class="num">题数</th><th class="col-nowrap">方向</th></tr></thead><tbody>{tr_rows_html}</tbody></table></div>
<h2>3. 逐题配对明细（点击任意行展开对比）</h2>
<div class="toolbar" id="diff-toolbar">
  <button type="button" class="chip active" data-filter="changed">仅变化题 ({ps["regressed_count"] + ps["improved_count"]})</button>
  <button type="button" class="chip" data-filter="regressed">仅退化 ({ps["regressed_count"]})</button>
  <button type="button" class="chip" data-filter="improved">仅修复 ({ps["improved_count"]})</button>
  <button type="button" class="chip" data-filter="all">全部配对题 ({ps["paired_count"]})</button>
  <select id="diff-ds" class="filter-input" aria-label="按数据集筛选"><option value="">全部数据集</option>{"".join(f'<option value="{escape(str(r["source_id"]))}">{escape(str(r["dataset_name"]))} ({r["paired_count"]})</option>' for r in diff_doc["by_dataset"])}</select>
  <input id="diff-search" class="filter-input" type="search" placeholder="搜索题目 ID 或题干…">
</div>
<div class="scroll"><table id="diff-table"><thead><tr><th class="col-nowrap">变化</th><th class="col-nowrap">题目 ID</th><th class="col-nowrap">数据集</th><th class="col-nowrap">题型</th><th class="col-nowrap">Base 结果与根因</th><th class="col-nowrap">Head 结果与根因</th><th class="num">分差</th></tr></thead><tbody>{"".join(q_rows_parts)}</tbody></table></div>
{unpaired_section_html}
</main>
<script>
(function(){{
  var tbl = document.getElementById('diff-table');
  var mode = 'changed', ds = '', q = '';
  function apply(){{
    tbl.querySelectorAll('tr.q-row').forEach(function(r){{
      var ch = r.getAttribute('data-change');
      var ok = (mode === 'all') || (mode === 'changed' && ch !== 'unchanged') || (mode === ch);
      if (ok && ds && r.getAttribute('data-ds') !== ds) ok = false;
      if (ok && q && (r.getAttribute('data-search') || '').indexOf(q) === -1) ok = false;
      r.hidden = !ok;
      var d = document.getElementById(r.getAttribute('data-target'));
      if (d && !ok) d.hidden = true;
    }});
  }}
  tbl.addEventListener('click', function(e){{
    var r = e.target.closest('tr.q-row');
    if (!r) return;
    var d = document.getElementById(r.getAttribute('data-target'));
    if (d) d.hidden = !d.hidden;
  }});
  document.getElementById('diff-toolbar').addEventListener('click', function(e){{
    var c = e.target.closest('button.chip');
    if (!c) return;
    mode = c.getAttribute('data-filter');
    document.querySelectorAll('#diff-toolbar .chip').forEach(function(x){{ x.classList.toggle('active', x === c); }});
    apply();
  }});
  document.getElementById('diff-ds').addEventListener('change', function(){{ ds = this.value; apply(); }});
  document.getElementById('diff-search').addEventListener('input', function(){{ q = this.value.trim().toLowerCase(); apply(); }});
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
