"""Paired two-run diff orchestration and regression gate evaluation."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.hashing import canonical_sha256
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.metrics.failure_diagnosis import failure_label
from mem_eval_workbench.reporting.diff_extract import (
    REPORT_JSON_NAME,
    build_report_config_diff,
    extract_run_meta,
    load_report_doc,
    opt_delta,
    question_side_summary,
    select_duration_rows_by_cutoff,
    select_questions_by_cutoff,
)
from mem_eval_workbench.reporting.diff_latency import (
    LatencyComparisonInput,
    build_latency_comparison,
)
from mem_eval_workbench.reporting.formatters import is_finite_number
from mem_eval_workbench.reporting.migrations import DAILY_DIFF_SCHEMA_VERSION
from mem_eval_workbench.reporting.theme import (
    DATASET_LABELS,
    sanitize_json_value,
)
from mem_eval_workbench.reporting.theme import (
    TASK_FAMILY_LABELS as FAMILY_LABELS,
)


@dataclass(frozen=True)
class DiffOptions:
    """Options and thresholds controlling paired diff evaluation."""

    cutoff: int | None = None
    max_score_drop_pct: float | None = 2.0
    max_regressed_count: int | None = None
    max_root_cause_spike: int | None = None
    max_retrieval_p95_increase_pct: float | None = None
    max_add_turn_p95_increase_pct: float | None = None


def _validate_options(opts: DiffOptions) -> None:
    for name, val in (
        ("max_score_drop_pct", opts.max_score_drop_pct),
        ("max_retrieval_p95_increase_pct", opts.max_retrieval_p95_increase_pct),
        ("max_add_turn_p95_increase_pct", opts.max_add_turn_p95_increase_pct),
    ):
        if val is not None and (not is_finite_number(val) or float(val) < 0):
            raise ValueError(f"{name} must be a finite non-negative number, got {val!r}")
    for name, val in (
        ("max_regressed_count", opts.max_regressed_count),
        ("max_root_cause_spike", opts.max_root_cause_spike),
    ):
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{name} must be a non-negative integer, got {val!r}")


def _build_group_rows(
    base_scores: Mapping[str, list[float]],
    head_scores: Mapping[str, list[float]],
    *,
    key_name: str,
    label_name: str,
    labels: Mapping[str, str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key in sorted(base_scores.keys()):
        b_vals, h_vals = base_scores[key], head_scores[key]
        b_pct = round(sum(b_vals) / len(b_vals) * 100.0, 2)
        h_pct = round(sum(h_vals) / len(h_vals) * 100.0, 2)
        rows.append(
            {
                key_name: key,
                label_name: labels.get(key, key or "—"),
                "paired_count": len(b_vals),
                "base_mean_score_percent": b_pct,
                "head_mean_score_percent": h_pct,
                "delta_mean_score_percent": round(h_pct - b_pct, 2),
                "improved": sum(1 for b, h in zip(b_vals, h_vals, strict=False) if h - b > 1e-6),
                "regressed": sum(1 for b, h in zip(b_vals, h_vals, strict=False) if h - b < -1e-6),
            }
        )
    return rows


def _pair_questions(
    base_qs: Mapping[tuple[str, str], Mapping[str, Any]],
    head_qs: Mapping[tuple[str, str], Mapping[str, Any]],
    base_dur: Mapping[tuple[str, str], Mapping[str, Any]],
    head_dur: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[str, Any]:
    all_keys = sorted(set(base_qs.keys()) | set(head_qs.keys()))
    paired_rows: list[dict[str, Any]] = []
    unpaired_base, unpaired_head, both_incomplete = [], [], []
    ds_base: dict[str, list[float]] = defaultdict(list)
    ds_head: dict[str, list[float]] = defaultdict(list)
    fam_base: dict[str, list[float]] = defaultdict(list)
    fam_head: dict[str, list[float]] = defaultdict(list)
    transitions: Counter[tuple[str, str]] = Counter()
    base_diag: Counter[str] = Counter()
    head_diag: Counter[str] = Counter()
    counts = {
        "improved": 0,
        "regressed": 0,
        "unchanged": 0,
        "bin_base": 0,
        "bin_head": 0,
        "bin_tot": 0,
    }
    for key in all_keys:
        src, qid = key
        bq, hq = base_qs.get(key), head_qs.get(key)
        ref_q = hq or bq or {}
        fam = str(ref_q.get("canonical_family") or ref_q.get("raw_family") or "")
        ds_name = str(ref_q.get("dataset_name") or DATASET_LABELS.get(src, src))
        b_side = question_side_summary(bq, base_dur.get(key))
        h_side = question_side_summary(hq, head_dur.get(key))
        b_ok = b_side["status"] == "succeeded" and b_side["score"] is not None
        h_ok = h_side["status"] == "succeeded" and h_side["score"] is not None
        if b_ok and h_ok:
            b_sc, h_sc = float(b_side["score"]), float(h_side["score"])
            delta = round(h_sc - b_sc, 6)
            kind = "improved" if delta > 1e-6 else ("regressed" if delta < -1e-6 else "unchanged")
            counts[kind] += 1
            ds_base[src].append(b_sc)
            ds_head[src].append(h_sc)
            fam_base[fam].append(b_sc)
            fam_head[fam].append(h_sc)
            if b_side["passed"] is not None and h_side["passed"] is not None:
                counts["bin_tot"] += 1
                counts["bin_base"] += int(bool(b_side["passed"]))
                counts["bin_head"] += int(bool(h_side["passed"]))
            base_diag[b_side["diag_code"]] += 1
            head_diag[h_side["diag_code"]] += 1
            if b_side["diag_code"] != h_side["diag_code"]:
                transitions[(b_side["diag_code"], h_side["diag_code"])] += 1
            hid = str((bq or {}).get("history_id") or (hq or {}).get("history_id") or "")
            paired_rows.append(
                {
                    "source_id": src,
                    "dataset_name": ds_name,
                    "query_id": qid,
                    "history_id": hid,
                    "canonical_family": fam,
                    "family_label": FAMILY_LABELS.get(fam, fam or "—"),
                    "question": str(ref_q.get("question") or ""),
                    "reference_answers": list(ref_q.get("reference_answers") or ()),
                    "change": kind,
                    "delta_score": delta,
                    "base": b_side,
                    "head": h_side,
                }
            )
        elif b_ok:
            unpaired_base.append(
                {
                    "source_id": src,
                    "dataset_name": ds_name,
                    "query_id": qid,
                    "base_status": b_side["status"],
                    "head_status": h_side["status"],
                    "head_error": h_side["error"],
                }
            )
        elif h_ok:
            unpaired_head.append(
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
    order = {"regressed": 0, "improved": 1, "unchanged": 2}
    paired_rows.sort(
        key=lambda r: (
            order[r["change"]],
            r["delta_score"] if r["change"] == "regressed" else -r["delta_score"],
            r["source_id"],
            r["query_id"],
        )
    )
    return {
        "union_count": len(all_keys),
        "paired_rows": paired_rows,
        "unpaired_base": unpaired_base,
        "unpaired_head": unpaired_head,
        "both_incomplete": both_incomplete,
        "ds_base": ds_base,
        "ds_head": ds_head,
        "fam_base": fam_base,
        "fam_head": fam_head,
        "transitions": transitions,
        "base_diag": base_diag,
        "head_diag": head_diag,
        "counts": counts,
    }


def _evaluate_score_rules(
    paired_summary: Mapping[str, Any],
    root_cause_deltas: Sequence[Mapping[str, Any]],
    opts: DiffOptions,
) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    if paired_summary["paired_count"] == 0:
        rules.append(
            {
                "rule": "no_paired_questions",
                "threshold": 1,
                "actual": 0,
                "message": (
                    f"共同成功配对题数为 0（并集 {paired_summary['total_union_questions']} 题，"
                    f"Base 独有 {paired_summary['unpaired_base_only_count']} / "
                    f"Head 独有 {paired_summary['unpaired_head_only_count']} / "
                    f"双边未完成 {paired_summary['both_incomplete_count']}），无法证明无回归"
                ),
            }
        )
    delta_pct = paired_summary["delta_mean_score_percent"]
    if (
        delta_pct is not None
        and opts.max_score_drop_pct is not None
        and delta_pct < -float(opts.max_score_drop_pct)
    ):
        rules.append(
            {
                "rule": "max_score_drop_pct",
                "threshold": -abs(float(opts.max_score_drop_pct)),
                "actual": delta_pct,
                "message": (
                    f"配对均分下降 {abs(delta_pct):.2f}pp"
                    f"（{paired_summary['base_mean_score_percent']:.2f}% -> "
                    f"{paired_summary['head_mean_score_percent']:.2f}%），"
                    f"超过阈值 {abs(float(opts.max_score_drop_pct)):.2f}pp"
                ),
            }
        )
    if (
        opts.max_regressed_count is not None
        and paired_summary["regressed_count"] > opts.max_regressed_count
    ):
        rules.append(
            {
                "rule": "max_regressed_count",
                "threshold": opts.max_regressed_count,
                "actual": paired_summary["regressed_count"],
                "message": (
                    f"退化题数 {paired_summary['regressed_count']} "
                    f"超过阈值 {opts.max_regressed_count}"
                ),
            }
        )
    if opts.max_root_cause_spike is not None:
        for item in root_cause_deltas:
            if item["code"] != "passed" and item["delta_count"] > opts.max_root_cause_spike:
                rules.append(
                    {
                        "rule": "max_root_cause_spike",
                        "code": item["code"],
                        "threshold": opts.max_root_cause_spike,
                        "actual": item["delta_count"],
                        "message": (
                            f"错因「{item['label']}」净增 +{item['delta_count']} 题"
                            f"（{item['base_count']} -> {item['head_count']}），"
                            f"超过阈值 {opts.max_root_cause_spike}"
                        ),
                    }
                )
    return rules


def _build_cost_comparison(
    base_meta: Mapping[str, Any], head_meta: Mapping[str, Any]
) -> dict[str, Any]:
    specs = (
        ("total_wall_seconds", 2),
        ("llm_total_tokens", 0),
        ("embedding_total_tokens", 0),
        ("llm_cache_hit_rate_percent", 2),
    )
    return {
        field: {
            "base": base_meta[field],
            "head": head_meta[field],
            "delta": opt_delta(base_meta[field], head_meta[field], digits),
        }
        for field, digits in specs
    }


def diff_runs(
    base_run: str | Path,
    head_run: str | Path,
    *,
    options: DiffOptions | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Build a strict paired intersection diff and regression gate between two runs."""
    opts = options if options is not None else DiffOptions(**kwargs)
    _validate_options(opts)
    base_path, base_doc = load_report_doc(base_run)
    head_path, head_doc = load_report_doc(head_run)
    base_meta, head_meta = (
        extract_run_meta(base_path, base_doc),
        extract_run_meta(head_path, head_doc),
    )

    base_k, base_qs = select_questions_by_cutoff(base_doc, cutoff=opts.cutoff)
    head_k, head_qs = select_questions_by_cutoff(head_doc, cutoff=opts.cutoff)
    if base_k != head_k:
        raise ValueError(
            f"Cutoff mismatch between base (Top {base_k}) and head (Top {head_k}); "
            "pass --cutoff explicitly to compare at a common retrieval depth"
        )
    base_dur = select_duration_rows_by_cutoff(base_doc, cutoff=base_k)
    head_dur = select_duration_rows_by_cutoff(head_doc, cutoff=head_k)
    paired = _pair_questions(base_qs, head_qs, base_dur, head_dur)
    paired_rows = paired["paired_rows"]
    paired_n, counts = len(paired_rows), paired["counts"]

    base_mean = (
        round(sum(r["base"]["score"] for r in paired_rows) / paired_n * 100.0, 2)
        if paired_n
        else None
    )
    head_mean = (
        round(sum(r["head"]["score"] for r in paired_rows) / paired_n * 100.0, 2)
        if paired_n
        else None
    )
    delta_mean = (
        round(head_mean - base_mean, 2) if base_mean is not None and head_mean is not None else None
    )
    bin_tot = counts["bin_tot"]
    base_bin = round(counts["bin_base"] / bin_tot * 100.0, 2) if bin_tot else None
    head_bin = round(counts["bin_head"] / bin_tot * 100.0, 2) if bin_tot else None
    delta_bin = (
        round(head_bin - base_bin, 2) if base_bin is not None and head_bin is not None else None
    )
    paired_summary = {
        "total_union_questions": paired["union_count"],
        "paired_count": paired_n,
        "unpaired_base_only_count": len(paired["unpaired_base"]),
        "unpaired_head_only_count": len(paired["unpaired_head"]),
        "both_incomplete_count": len(paired["both_incomplete"]),
        "base_mean_score_percent": base_mean,
        "head_mean_score_percent": head_mean,
        "delta_mean_score_percent": delta_mean,
        "paired_binary_total": bin_tot,
        "base_binary_accuracy_percent": base_bin,
        "head_binary_accuracy_percent": head_bin,
        "delta_binary_accuracy_percent": delta_bin,
        "improved_count": counts["improved"],
        "regressed_count": counts["regressed"],
        "unchanged_count": counts["unchanged"],
        "net_wins": counts["improved"] - counts["regressed"],
    }
    root_cause_transitions = [
        {
            "from_code": sc,
            "from_label": failure_label(sc),
            "to_code": dc,
            "to_label": failure_label(dc),
            "count": cnt,
            "direction": (
                "regressed"
                if sc == "passed" and dc != "passed"
                else ("improved" if sc != "passed" and dc == "passed" else "shifted")
            ),
        }
        for (sc, dc), cnt in paired["transitions"].most_common()
    ]
    all_codes = sorted(set(paired["base_diag"].keys()) | set(paired["head_diag"].keys()))
    root_cause_deltas = [
        {
            "code": code,
            "label": failure_label(code),
            "base_count": paired["base_diag"].get(code, 0),
            "head_count": paired["head_diag"].get(code, 0),
            "delta_count": paired["head_diag"].get(code, 0) - paired["base_diag"].get(code, 0),
        }
        for code in all_codes
    ]
    triggered_rules = _evaluate_score_rules(paired_summary, root_cause_deltas, opts)
    latency_cmp, lat_rules = build_latency_comparison(
        LatencyComparisonInput(
            base_doc=base_doc,
            head_doc=head_doc,
            base_meta=base_meta,
            head_meta=head_meta,
            paired_rows=paired_rows,
            base_dur_rows=base_dur,
            head_dur_rows=head_dur,
            max_retrieval_p95_increase_pct=opts.max_retrieval_p95_increase_pct,
            max_add_turn_p95_increase_pct=opts.max_add_turn_p95_increase_pct,
        )
    )
    triggered_rules.extend(lat_rules)
    doc: dict[str, Any] = {
        "schema_version": DAILY_DIFF_SCHEMA_VERSION,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "cutoff": {"base": base_k, "head": head_k},
        "base": base_meta,
        "head": head_meta,
        "config_diff": build_report_config_diff(base_doc, head_doc),
        "paired_summary": paired_summary,
        "by_dataset": _build_group_rows(
            paired["ds_base"],
            paired["ds_head"],
            key_name="source_id",
            label_name="dataset_name",
            labels=DATASET_LABELS,
        ),
        "by_family": _build_group_rows(
            paired["fam_base"],
            paired["fam_head"],
            key_name="canonical_family",
            label_name="family_label",
            labels=FAMILY_LABELS,
        ),
        "root_cause_transitions": root_cause_transitions,
        "root_cause_deltas": root_cause_deltas,
        "cost_comparison": _build_cost_comparison(base_meta, head_meta),
        "latency_comparison": latency_cmp,
        "regression_gate": {
            "passed": not triggered_rules,
            "triggered": bool(triggered_rules),
            "triggered_rules": triggered_rules,
            "thresholds": {
                "max_score_drop_pct": opts.max_score_drop_pct,
                "max_regressed_count": opts.max_regressed_count,
                "max_root_cause_spike": opts.max_root_cause_spike,
                "max_retrieval_p95_increase_pct": opts.max_retrieval_p95_increase_pct,
                "max_add_turn_p95_increase_pct": opts.max_add_turn_p95_increase_pct,
            },
            "top_regressions": [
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
            ][:10],
        },
        "questions": paired_rows,
        "unpaired": {
            "base_only": paired["unpaired_base"],
            "head_only": paired["unpaired_head"],
            "both_incomplete": paired["both_incomplete"],
        },
    }
    clean_doc = sanitize_json_value(doc)
    hashable = {k: v for k, v in clean_doc.items() if k != "generated_at"}
    clean_doc["diff_content_sha256"] = canonical_sha256(hashable)
    return clean_doc


def build_regression_webhook_payload(
    diff_doc: Mapping[str, Any],
    *,
    diff_paths: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a compact webhook alert payload from a paired diff document."""
    ps, gate = diff_doc["paired_summary"], diff_doc["regression_gate"]
    base, head = diff_doc["base"], diff_doc["head"]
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


__all__ = [
    "REPORT_JSON_NAME",
    "DiffOptions",
    "build_regression_webhook_payload",
    "diff_runs",
]
