"""Cross-day evaluation trend aggregation and Markdown rendering."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.reporting.formatters import md_cell
from mem_eval_workbench.reporting.migrations import (
    DAILY_TREND_SCHEMA_VERSION,
    is_report_official_main,
    is_smoke_run,
    normalize_daily_report,
    normalize_daily_trend,
)
from mem_eval_workbench.reporting.report_diagnostics import REPORT_FILENAMES
from mem_eval_workbench.reporting.trend_order import display_rows

_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T_-].*)?$")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _batch_suite_meta(date_dir: Path) -> dict[str, Any]:
    suite_path = date_dir / ".console-suite" / "suite.json"
    if not suite_path.is_file():
        return {}
    try:
        doc = json.loads(suite_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _extract_trend_row(root: Path, run_dir: Path) -> dict[str, Any] | None:
    json_path = run_dir / REPORT_FILENAMES[0]
    try:
        st = json_path.stat()
    except OSError:
        return None
    cached = _parse_trend_row(str(root), str(run_dir), st.st_mtime_ns, st.st_size)
    if cached is None:
        return None
    return _with_links(root, run_dir, deepcopy(cached))


def _with_links(root: Path, run_dir: Path, row: dict[str, Any]) -> dict[str, Any]:
    md_path, html_path = run_dir / REPORT_FILENAMES[1], run_dir / REPORT_FILENAMES[2]
    row["report_md"] = os.path.relpath(md_path, root) if md_path.is_file() else None
    row["report_html"] = os.path.relpath(html_path, root) if html_path.is_file() else None
    row["has_summary"] = (run_dir.parent / "daily-summary.html").is_file()
    return row


@lru_cache(maxsize=1024)
def _parse_trend_row(
    root_str: str, run_str: str, mtime_ns: int, size: int
) -> dict[str, Any] | None:
    """Parse one immutable report JSON into a trend row; keyed by file stat so edits invalidate."""
    del size
    root, run_dir = Path(root_str), Path(run_str)
    try:
        raw = json.loads((run_dir / REPORT_FILENAMES[0]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _trend_row(root, run_dir, raw, mtime_ns)


def _trend_row(root: Path, run_dir: Path, raw: Any, mtime_ns: int) -> dict[str, Any] | None:
    date_dir = run_dir.parent
    json_path = run_dir / REPORT_FILENAMES[0]
    if not isinstance(raw, dict):
        return None
    try:
        report = normalize_daily_report(raw)
        s1 = report["1_test_subject"]
        s2 = report["2_config_group"]
        s3 = report["3_question_results_and_accuracy"]
        acc = s3["overall_accuracy"]
        tot = report["4_question_token_usage_by_stage"]["totals_by_stage"]
        cache = report["6_cache_hit_rate_stats"]
        if not all(isinstance(sec, dict) for sec in (s1, s2, s3, acc, tot, cache)):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None

    diag_sum = (
        s3["failure_diagnosis_summary"]
        if isinstance(s3.get("failure_diagnosis_summary"), dict)
        else {}
    )
    diag_counts = {
        str(item["code"]): int(item.get("count") or 0)
        for item in (diag_sum.get("by_category") or ())
        if isinstance(item, dict) and item.get("code")
    }
    selection = s1["selection"] if isinstance(s1.get("selection"), dict) else {}
    raw_sel_key = selection.get("selection_key")
    selection_key = str(raw_sel_key).strip() if raw_sel_key not in (None, "") else ""
    planned, succeeded = acc.get("planned_questions"), acc.get("succeeded_questions")
    is_complete = (
        _is_strict_int(planned)
        and _is_strict_int(succeeded)
        and planned > 0
        and succeeded == planned
    )
    sort_ts = str(
        s1.get("started_at")
        or report.get("generated_at")
        or datetime.fromtimestamp(mtime_ns / 1e9, tz=SHANGHAI_TZ).isoformat(timespec="seconds")
    )
    all_llm = tot["all_llm"] if isinstance(tot.get("all_llm"), dict) else {}
    all_emb = tot["all_embedding"] if isinstance(tot.get("all_embedding"), dict) else {}
    llm_cache = cache["llm_cache"] if isinstance(cache.get("llm_cache"), dict) else {}
    emb_cache = cache["embedding_cache"] if isinstance(cache.get("embedding_cache"), dict) else {}
    s5 = (
        report["5_question_duration_by_stage"]
        if isinstance(report.get("5_question_duration_by_stage"), dict)
        else {}
    )
    lp = s5["latency_profile"] if isinstance(s5.get("latency_profile"), dict) else {}
    lw = lp["write"] if isinstance(lp.get("write"), dict) else {}
    lr = lp["retrieval"] if isinstance(lp.get("retrieval"), dict) else {}
    le = lp["user_e2e"] if isinstance(lp.get("user_e2e"), dict) else {}
    lw_ack = lw["add_ack_ms"] if isinstance(lw.get("add_ack_ms"), dict) else {}
    lr_net = lr["net_ms"] if isinstance(lr.get("net_ms"), dict) else {}
    lr_loc = lr["local_engine_ms"] if isinstance(lr.get("local_engine_ms"), dict) else {}
    le_net = le["net_seconds"] if isinstance(le.get("net_seconds"), dict) else {}
    is_official = is_report_official_main(s1)
    pm_s2 = s2["profile_metadata"] if isinstance(s2.get("profile_metadata"), dict) else {}
    llm_s2 = s2["llm"] if isinstance(s2.get("llm"), dict) else {}
    judge_s2 = s2["judge_llm"] if isinstance(s2.get("judge_llm"), dict) else {}
    sut_model = str(llm_s2.get("model") or "")
    return {
        "run_date": str(s1.get("run_date") or date_dir.name)[:10],
        "batch_id": date_dir.name,
        "date_dir": date_dir.name,
        "run_dir": os.path.relpath(run_dir, root),
        "subject_id": str(s1.get("subject_id", "")),
        "subject_name": str(s1.get("subject_name", "")),
        "subject_type": str(s1.get("subject_type", "")),
        "repository": str(s1.get("sut_repo") or s1.get("repository") or "").strip(),
        "sut_ref": str(s1.get("ref") or s1.get("sut_branch") or "").strip(),
        "sut_mr": str(s1.get("sut_mr") or "").strip(),
        "is_custom_branch": not is_official,
        "is_official_main": is_official,
        "config_group": str(s2.get("config_group", "")),
        "config_fingerprint": str(
            pm_s2.get("config_fingerprint") or s2.get("method_fingerprint") or ""
        )[:12],
        "sut_model": sut_model,
        "judge_model": str(judge_s2.get("model") or pm_s2.get("judge_model") or sut_model),
        "commit": str(s1.get("commit", ""))[:12],
        "selection_key": selection_key,
        "generated_at": str(report.get("generated_at") or ""),
        "started_at": str(s1.get("started_at") or ""),
        "completion_reason": str(s1.get("completion_reason") or ""),
        "_sort_ts": sort_ts,
        "is_complete": is_complete,
        "planned_questions": planned,
        "succeeded_questions": succeeded,
        "overall_mean_score_percent": acc.get("overall_mean_score_percent"),
        "binary_accuracy_percent": acc.get("binary_accuracy_percent"),
        "evidence_recall_at_k_percent": diag_sum.get("evidence_recall_at_k_percent"),
        "failure_diagnosis_counts": diag_counts,
        "llm_total_tokens": all_llm.get("total_tokens"),
        "embedding_total_tokens": all_emb.get("total_tokens"),
        "total_wall_seconds": s1.get("total_wall_seconds"),
        "write_mode": lw.get("write_mode"),
        "add_turn_p50_ms": lw_ack.get("p50"),
        "add_turn_p95_ms": lw_ack.get("p95"),
        "add_effective_turn_ms": lw.get("weighted_effective_turn_ms"),
        "retrieval_p50_ms": lr_net.get("p50"),
        "retrieval_p95_ms": lr_net.get("p95"),
        "retrieval_local_p95_ms": lr_loc.get("p95"),
        "user_e2e_p50_s": le_net.get("p50"),
        "user_e2e_p95_s": le_net.get("p95"),
        "llm_cache_hit_rate_percent": llm_cache.get("hit_rate_percent"),
        "embedding_cache_hit_rate_percent": emb_cache.get("item_hit_rate_percent"),
        "report_json": os.path.relpath(json_path, root),
    }


def _collect_batch_rows(root: Path, date_dir: Path) -> list[dict[str, Any]]:
    suite_meta = _batch_suite_meta(date_dir)
    is_profile_suite = str(suite_meta.get("trigger_source") or "").strip() == "profile_suite"
    is_weekly = (
        suite_meta.get("routine_plan") == "weekly_locomo"
        or suite_meta.get("trigger_source") == "weekly_schedule"
    )
    suite_non_official = (
        is_profile_suite or is_weekly or suite_meta.get("is_official_main") is False
    )
    batch_rows: list[dict[str, Any]] = []
    for run_dir in sorted(date_dir.iterdir()):
        if not run_dir.is_dir() or run_dir.name.startswith((".", "_")):
            continue
        row = _extract_trend_row(root, run_dir)
        if row is not None:
            batch_rows.append(row)
    agent_rows = [item for item in batch_rows if item.get("subject_id") == "agent_memory"]
    batch_non_official = suite_non_official or (
        bool(agent_rows)
        and all(not bool(item.get("is_official_main", True)) for item in agent_rows)
    )
    if batch_non_official:
        for item in batch_rows:
            item["is_official_main"] = False
            item["is_custom_branch"] = True
            if is_profile_suite:
                item["is_profile_suite"] = True
    return batch_rows


def _archive_reason(row: Mapping[str, Any]) -> str:
    if row.get("is_profile_suite"):
        return "对比实验/参数扫描（不纳入主趋势）"
    if row.get("is_custom_branch"):
        label = row.get("sut_ref") or row.get("repository") or "自定义分支"
        return f"自定义分支/Fork（{label}）"
    if row.get("is_smoke"):
        return "冒烟/迷你集（不纳入主趋势）"
    return "已被同日更新运行替代" if row.get("is_complete") else "未完成/失败"


def build_daily_trend(reports_root: str | Path) -> dict[str, Any]:
    """Aggregate all preserved daily subject reports across dates into a trend table."""
    root = Path(reports_root).resolve()
    rows: list[dict[str, Any]] = []
    if root.is_dir():
        for date_dir in sorted(root.iterdir()):
            if date_dir.is_dir() and _DATE_DIR_RE.match(date_dir.name):
                rows.extend(_collect_batch_rows(root, date_dir))

    return _summarize(root, rows, weekly=False)


def build_period_trend(
    root: Path, reports: Mapping[Path, Mapping[str, Any]], *, weekly: bool
) -> dict[str, Any]:
    """Aggregate prefiltered catalog metadata without reading large question arrays again."""
    rows: list[dict[str, Any]] = []
    for run_dir, report in reports.items():
        day = run_dir.parent
        row = _trend_row(root, run_dir, report, 0)
        if row is None:
            continue
        row["run_date"] = day.name[:10]
        row["_sort_ts"] = day.name
        if weekly:
            try:
                week = datetime.fromisoformat(row["run_date"]).isocalendar()
            except ValueError:
                continue
            row["week"] = f"{week.year}-W{week.week:02}"
            row["is_official_main"] = False
        rows.append(_with_links(root, run_dir, row))
    return _summarize(root, rows, weekly=weekly)


def _summarize(root: Path, rows: list[dict[str, Any]], *, weekly: bool) -> dict[str, Any]:
    rows.sort(
        key=lambda item: (
            item["run_date"],
            item["_sort_ts"],
            item["subject_id"],
            item["config_group"],
            item["selection_key"],
            item["run_dir"],
        )
    )
    latest_complete: dict[tuple[str, str, str, str], int] = {}
    for idx, row in enumerate(rows):
        row.pop("_sort_ts", None)
        row["is_smoke"] = is_smoke_run(
            selection_key=str(row.get("selection_key") or ""),
            run_dir_name=str(row.get("run_dir") or ""),
            planned_questions=row.get("planned_questions"),
        )
        eligible = weekly or not row.get("is_custom_branch")
        if row["is_complete"] and eligible and not row["is_smoke"]:
            day_key = (
                row.get("week", row["run_date"]),
                row["subject_id"],
                row["config_group"],
                row["selection_key"],
            )
            latest_complete[day_key] = idx

    primary_indices = set(latest_complete.values())
    primary_rows: list[dict[str, Any]] = []
    archived_rows: list[dict[str, Any]] = []
    prev_score: dict[tuple[str, str, str], float] = {}
    for idx, row in enumerate(rows):
        group = (row["subject_id"], row["config_group"], row["selection_key"])
        score = row.get("overall_mean_score_percent")
        if idx in primary_indices:
            prev = prev_score.get(group)
            if isinstance(score, (int, float)) and not isinstance(score, bool):
                row["delta_mean_score_percent"] = (
                    round(float(score) - float(prev), 2) if isinstance(prev, (int, float)) else None
                )
                prev_score[group] = float(score)
            else:
                row["delta_mean_score_percent"] = None
            row["is_primary_daily_run"] = not weekly
            primary_rows.append(row)
        else:
            row["delta_mean_score_percent"] = None
            row["is_primary_daily_run"] = False
            if weekly:
                row["archive_reason"] = (
                    "已被同周更新运行替代" if row["is_complete"] else "未完成/失败"
                )
            else:
                row["archive_reason"] = _archive_reason(row)
            archived_rows.append(row)

    return {
        "schema_version": DAILY_TREND_SCHEMA_VERSION,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "reports_root": str(root),
        "date_count": len({r.get("week", r["run_date"]) for r in rows}),
        "period": "weekly" if weekly else "daily",
        "report_count": len(rows),
        "primary_report_count": len(primary_rows),
        "archived_report_count": len(archived_rows),
        "rows": rows,
        "primary_rows": primary_rows,
        "archived_rows": archived_rows,
    }


def _fmt_trend_val(value: Any, suffix: str = "", *, signed: bool = False) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, float):
        prefix = "+" if signed and value > 0 else ""
        return f"{prefix}{value:.2f}{suffix}"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}{suffix}"
    return f"{value}{suffix}"


def _trend_row_cells(row: Mapping[str, Any], *, include_reason: bool = False) -> list[str]:
    links = [
        f"[{tag}]({row[key]})"
        for tag, key in (("HTML", "report_html"), ("MD", "report_md"), ("JSON", "report_json"))
        if row.get(key)
    ]
    done = (
        f"{row.get('succeeded_questions', 0)}/{row.get('planned_questions', 0)}"
        if row.get("planned_questions") is not None
        else "—"
    )
    r50 = _fmt_trend_val(row.get("retrieval_p50_ms"))
    r95 = _fmt_trend_val(row.get("retrieval_p95_ms"))
    ret_pair = (
        f"{r50} / {r95}"
        if (row.get("retrieval_p50_ms") is not None or row.get("retrieval_p95_ms") is not None)
        else "—"
    )
    if row.get("add_turn_p50_ms") is not None:
        w50 = _fmt_trend_val(row.get("add_turn_p50_ms"))
        weff = _fmt_trend_val(row.get("add_effective_turn_ms"))
        write_cell = f"{w50} / 均摊 {weff} (异步)" if row.get("write_mode") == "async" else w50
    elif row.get("add_effective_turn_ms") is not None:
        write_cell = f"均摊 {_fmt_trend_val(row.get('add_effective_turn_ms'))}"
    else:
        write_cell = "—"
    return [
        str(row.get("run_date") or "—"),
        str(row.get("subject_name") or row.get("subject_id") or "—"),
        str(row.get("config_group") or "—"),
        f"`{row['selection_key']}`" if row.get("selection_key") else "—",
        f"`{row['commit']}`" if row.get("commit") else "—",
        done,
        _fmt_trend_val(row.get("overall_mean_score_percent"), "%"),
        (
            str(row.get("archive_reason") or "—")
            if include_reason
            else _fmt_trend_val(row.get("delta_mean_score_percent"), "%", signed=True)
        ),
        ret_pair,
        write_cell,
        _fmt_trend_val(row.get("llm_total_tokens")),
        _fmt_trend_val(row.get("total_wall_seconds")),
        _fmt_trend_val(row.get("llm_cache_hit_rate_percent"), "%"),
        _fmt_trend_val(row.get("embedding_cache_hit_rate_percent"), "%"),
        " · ".join(links) if links else "—",
    ]


def render_daily_trend_markdown(trend: Mapping[str, Any]) -> str:
    """Render a cross-day trend payload into Markdown."""
    norm = normalize_daily_trend(trend)
    primary_rows = norm.get("primary_rows") or []
    archived_rows = norm.get("archived_rows") or []
    weekly = norm.get("period") == "weekly"
    unit = "周" if weekly else "天"
    sep_row = "|" + " --- |" * 15
    tail_cols = (
        "检索 P50/P95 (ms) | 写入 P50 (ms/turn) | LLM Token | 总耗时（秒） | "
        "LLM 缓存 | Embedding 缓存 | 详细报告 |"
    )
    lines = [
        "# LoCoMo 周评历史趋势报告" if weekly else "# 每日评测历史趋势报告",
        "",
        (
            f"> 更新时间：{norm['generated_at']} | 累计留存 {norm['date_count']} {unit} / "
            f"{norm['report_count']} 份评测报告（主表展示每期最新完整运行共 "
            f"{len(primary_rows)} 条；另归档重复与未完成记录 {len(archived_rows)} 条）"
        ),
        "",
    ]
    if primary_rows:
        lines.extend(
            [
                "| 评测日期 | 测试对象 | 配置组 | 样本集 | 代码版本 | "
                f"完成题数 | 总正确率 | 较上次变化 | {tail_cols}",
                sep_row,
            ]
        )
        for row in display_rows(primary_rows):
            lines.append("| " + " | ".join(md_cell(c) for c in _trend_row_cells(row)) + " |")
    else:
        lines.append("尚无完整的评测运行记录。")

    if archived_rows:
        lines.extend(
            [
                "",
                "<details>",
                (
                    f"<summary>历史重跑与未完成/失败记录归档"
                    f"（共 {len(archived_rows)} 条，点击展开）</summary>"
                ),
                "",
                "| 评测日期 | 测试对象 | 配置组 | 样本集 | 代码版本 | "
                f"完成题数 | 总正确率 | 归档原因 | {tail_cols}",
                sep_row,
            ]
        )
        for row in display_rows(archived_rows, archived=True):
            lines.append(
                "| "
                + " | ".join(md_cell(c) for c in _trend_row_cells(row, include_reason=True))
                + " |"
            )
        lines.extend(["", "</details>"])
    lines.append("")
    return "\n".join(lines)
