"""Daily multi-subject comparison & summary report generator (JSON + Markdown + HTML).

Reads all per-subject `daily_eval_report.json` files inside a `<reports_root>/<YYYY-MM-DD>/`
directory (read-only) and produces one self-contained daily summary report grouped by
`selection_key` (so 8-question smoke runs and 390-question daily runs never cross-contaminate):

  1. Daily Overview Comparison (accuracy, deltas, tokens, duration, cache hit rates, links)
  2. Per-Dataset & Per-Task-Family Accuracy Matrix
  3. Per-Stage Token Cost & Latency Comparison
  4. LLM & Embedding Cache Hit Rate Comparison
  5. Per-Question Disagreement / Win-Loss Diff (highlighting baseline losses first)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from failure_diagnosis import _safe_rank
from report_theme import (
    REPORT_THEME_CSS,
    TASK_FAMILY_LABELS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_topbar_html,
    sanitize_json_value,
)

DAILY_SUMMARY_SCHEMA_VERSION = 1
DAILY_SUMMARY_KIND = "daily_multi_subject_summary_report"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
REPORT_JSON_NAME = "daily_eval_report.json"
REPORT_MD_NAME = "daily_eval_report.md"
REPORT_HTML_NAME = "daily_eval_report.html"
SUMMARY_FILENAMES = (
    "daily-summary.json",
    "daily-summary.md",
    "daily-summary.html",
)
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp)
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


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _round_opt(value: float | None, digits: int = 2) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    val = float(value)
    if not math.isfinite(val):
        return None
    return round(val, digits)


def _fmt_num(value: Any, *, digits: int = 2) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "—"
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.{digits}f}"
    return str(value)


def _fmt_pct(value: float | None, *, signed: bool = False) -> str:
    if value is None or isinstance(value, bool) or not math.isfinite(float(value)):
        return "—"
    val = float(value)
    prefix = "+" if signed and val > 0 else ""
    return f"{prefix}{val:.2f}%"


def _md_escape(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    lines = [
        "| " + " | ".join(_md_escape(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_escape(c) for c in row) + " |")
    return lines


_SUBJECT_LABEL_RE = re.compile(r"^(.+?)\s*\(([^)]+)\)(.*)$")
_INLINE_BOLD_RE = re.compile(r"\*\*([^\n*][^\n]*?)\*\*")
_ISO_DATE_PREFIX_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _split_subject_label(label: str) -> tuple[str, str]:
    text = str(label or "").strip()
    m = _SUBJECT_LABEL_RE.match(text)
    if not m:
        return text, ""
    main = m.group(1).strip()
    sub = m.group(2).strip()
    tail = m.group(3).strip()
    if tail:
        sub = f"{sub} {tail}"
    return main, sub


def _subject_th_html(label: str, *, extra_class: str = "") -> str:
    main, sub = _split_subject_label(label)
    cls = f"col-subj {extra_class}".strip()
    sub_html = f'<div class="th-sub">{escape(sub)}</div>' if sub else ""
    return f'<th class="{cls}"><div class="th-main">{escape(main)}</div>{sub_html}</th>'


def _render_inline_bold_html(text: str) -> str:
    """Escape untrusted text first, then safely render **bold** spans."""
    escaped = escape(str(text or ""))
    return _INLINE_BOLD_RE.sub(r"<strong>\1</strong>", escaped)


def _context_already_has_timestamp(ts: str, content: str) -> bool:
    ts_str = str(ts or "").strip()
    if not ts_str:
        return False
    m = _ISO_DATE_PREFIX_RE.search(ts_str)
    if not m:
        return False
    date_part = m.group(1)
    head = str(content or "").lstrip()[:48]
    return date_part in head


def _html_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    col_classes: Sequence[str] | None = None,
    table_class: str = "",
    raw_headers: bool = False,
) -> str:
    if raw_headers:
        head = "".join(str(h) for h in headers)
    else:
        head_parts = []
        for idx, h in enumerate(headers):
            cls = (
                col_classes[idx]
                if col_classes and idx < len(col_classes) and col_classes[idx]
                else ""
            )
            cls_attr = f' class="{cls}"' if cls else ""
            label_html = "<br>".join(escape(part) for part in str(h).split("\n"))
            head_parts.append(f"<th{cls_attr}>{label_html}</th>")
        head = "".join(head_parts)
    body_parts = []
    for row in rows:
        tds = []
        for idx, cell in enumerate(row):
            cls = (
                col_classes[idx]
                if col_classes and idx < len(col_classes) and col_classes[idx]
                else ""
            )
            cls_attr = f' class="{cls}"' if cls else ""
            tds.append(f"<td{cls_attr}>{cell}</td>")
        body_parts.append("<tr>" + "".join(tds) + "</tr>")
    tbl_cls = f' class="{table_class}"' if table_class else ""
    return f'<div class="scroll"><table{tbl_cls}><thead><tr>{head}</tr></thead><tbody>{"".join(body_parts)}</tbody></table></div>'


@dataclass(frozen=True)
class LoadedSubjectReport:
    run_dir_rel: str
    label: str
    subject_id: str
    subject_name: str
    subject_type: str
    config_group: str
    selection_key: str
    selection_digest: str
    primary_cutoff: int
    report: Mapping[str, Any]
    report_json: str
    report_md: str | None
    report_html: str | None
    sort_ts: str = ""
    is_complete: bool = False


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strict_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _as_dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _normalize_selection_key(s1: Mapping[str, Any]) -> str:
    sel = _as_dict(s1.get("selection"))
    raw = sel.get("selection_key")
    text = str(raw).strip() if raw not in (None, "") else ""
    return text or "unknown"


def _load_previous_complete_scores(
    reports_root: Path, *, before_date: str
) -> dict[tuple[str, str, str], float]:
    """Find the most recent complete run score strictly before `before_date` per (subject, config_group, selection_key).

    Uses chronological ordering (date_dir, started_at/generated_at/mtime, run_dir) matching
    `daily_runner.build_daily_trend()` so both reports agree on `vs 上次` deltas.
    """
    candidates: list[tuple[tuple[str, str, str], tuple[str, str, str], float]] = []
    if not reports_root.is_dir():
        return {}
    before_day = before_date[:10]
    for date_dir in sorted(reports_root.iterdir()):
        if not date_dir.is_dir() or not _DATE_DIR_RE.match(date_dir.name):
            continue
        if date_dir.name[:10] >= before_day:
            continue
        for run_dir in sorted(date_dir.iterdir()):
            if (
                not run_dir.is_dir()
                or run_dir.name.startswith(".")
                or run_dir.name.startswith("_")
            ):
                continue
            json_path = run_dir / REPORT_JSON_NAME
            if not json_path.is_file():
                continue
            try:
                doc = json.loads(json_path.read_text(encoding="utf-8"))
                if not isinstance(doc, dict):
                    continue
                s1 = doc["1_test_subject"]
                s2 = doc["2_config_group"]
                s3 = doc["3_question_results_and_accuracy"]
                acc = s3["overall_accuracy"] if isinstance(s3, dict) else None
                if not all(isinstance(x, dict) for x in (s1, s2, acc)):
                    continue
                planned = acc.get("planned_questions")
                succeeded = acc.get("succeeded_questions")
                score = acc.get("overall_mean_score_percent")
                if not (
                    _is_strict_int(planned)
                    and _is_strict_int(succeeded)
                    and planned > 0
                    and succeeded == planned
                    and _is_strict_number(score)
                ):
                    continue
                if bool(s1.get("is_custom_branch")) or s1.get("is_official_main") is False:
                    continue
                try:
                    _tpl_dir = str(Path(__file__).resolve().parents[1] / "template")
                    if _tpl_dir not in sys.path:
                        sys.path.insert(0, _tpl_dir)
                    from evaluation.control import sut_source as _sut_source
                    if not _sut_source.is_report_official_main(s1):
                        continue
                except Exception:
                    pass
                sel_key = _normalize_selection_key(s1)
                low_sel = sel_key.lower()
                low_run = run_dir.name.lower()
                acc_planned = _as_dict(_as_dict(doc.get("3_question_results_and_accuracy")).get("overall_accuracy")).get("planned_questions")
                if (
                    bool(s1.get("is_smoke"))
                    or low_run.endswith(("__smoke", "-smoke", "__mini8", "-mini8"))
                    or any(tok in low_sel for tok in ("smoke", "mini", "console-one", "one-", "targeted", "custom"))
                    or (low_sel not in ("", "unknown") and not low_sel.startswith("daily") and _is_strict_int(acc_planned) and 0 < acc_planned <= 16)
                ):
                    continue
                sort_ts = str(
                    s1.get("started_at")
                    or doc.get("generated_at")
                    or datetime.fromtimestamp(
                        json_path.stat().st_mtime, tz=SHANGHAI_TZ
                    ).isoformat(timespec="seconds")
                )
                group_key = (
                    str(s1.get("subject_id") or "").strip() or "unknown",
                    str(s2.get("config_group") or "").strip() or "default",
                    sel_key,
                )
                candidates.append(
                    ((date_dir.name, sort_ts, run_dir.name), group_key, float(score))
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue

    candidates.sort(key=lambda item: item[0])
    latest: dict[tuple[str, str, str], float] = {}
    for _order_key, group_key, score in candidates:
        latest[group_key] = score
    return latest


def _read_subject_report(child: Path, rel: str) -> LoadedSubjectReport:
    json_path = child / REPORT_JSON_NAME
    doc = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("report root must be a JSON object")
    for section_key in (
        "1_test_subject",
        "2_config_group",
        "3_question_results_and_accuracy",
        "4_question_token_usage_by_stage",
        "5_question_duration_by_stage",
        "6_cache_hit_rate_stats",
    ):
        if not isinstance(doc.get(section_key), dict):
            raise ValueError(f"missing or invalid section {section_key}")
    s1 = doc["1_test_subject"]
    s2 = doc["2_config_group"]
    s3 = doc["3_question_results_and_accuracy"]
    s4 = doc["4_question_token_usage_by_stage"]
    if not isinstance(s3.get("overall_accuracy"), dict):
        raise ValueError(
            "missing or invalid 3_question_results_and_accuracy.overall_accuracy"
        )
    if s3.get("questions") is not None and not isinstance(
        s3.get("questions"), list
    ):
        raise ValueError(
            "invalid 3_question_results_and_accuracy.questions"
        )
    if not isinstance(s4.get("totals_by_stage"), dict):
        raise ValueError(
            "missing or invalid 4_question_token_usage_by_stage.totals_by_stage"
        )
    raw_pc = s3.get("primary_cutoff")
    if raw_pc is None:
        raw_pc = s2.get("primary_cutoff")
    if raw_pc is None:
        primary_cutoff = 50
    else:
        if isinstance(raw_pc, bool):
            raise ValueError("primary_cutoff must not be boolean")
        primary_cutoff = int(raw_pc)
        if primary_cutoff <= 0:
            raise ValueError("primary_cutoff must be positive")
    subject_id = str(s1.get("subject_id") or "").strip() or "unknown"
    subject_name = str(s1.get("subject_name") or "").strip() or subject_id
    subject_type = (
        str(s1.get("subject_type") or "").strip() or "agent_memory"
    )
    config_group = str(s2.get("config_group") or "").strip() or "default"
    sel = _as_dict(s1.get("selection"))
    selection_key = _normalize_selection_key(s1)
    selection_digest = str(sel.get("selection_digest") or "")
    acc = s3["overall_accuracy"]
    planned_q = acc.get("planned_questions")
    succeeded_q = acc.get("succeeded_questions")
    is_complete = (
        _is_strict_int(planned_q)
        and _is_strict_int(succeeded_q)
        and planned_q > 0
        and succeeded_q == planned_q
    )
    sort_ts = str(
        s1.get("started_at")
        or doc.get("generated_at")
        or datetime.fromtimestamp(
            json_path.stat().st_mtime, tz=SHANGHAI_TZ
        ).isoformat(timespec="seconds")
    )
    return LoadedSubjectReport(
        run_dir_rel=rel, label=f"{subject_name} ({config_group})", subject_id=subject_id,
        subject_name=subject_name, subject_type=subject_type, config_group=config_group,
        selection_key=selection_key, selection_digest=selection_digest, primary_cutoff=primary_cutoff,
        report=doc, report_json=f"{rel}/{REPORT_JSON_NAME}",
        report_md=f"{rel}/{REPORT_MD_NAME}" if (child / REPORT_MD_NAME).is_file() else None,
        report_html=f"{rel}/{REPORT_HTML_NAME}" if (child / REPORT_HTML_NAME).is_file() else None,
        sort_ts=sort_ts, is_complete=is_complete,
    )


def collect_date_subject_reports(
    date_dir: Path,
) -> tuple[list[LoadedSubjectReport], list[dict[str, str]]]:
    """Load all valid daily reports inside a date directory."""
    root = date_dir.resolve()
    parsed: list[LoadedSubjectReport] = []
    skipped: list[dict[str, str]] = []
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.name.startswith((".", "_")) or not (child / REPORT_JSON_NAME).is_file():
                continue
            try:
                parsed.append(_read_subject_report(child, child.name))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                skipped.append({"run_dir": child.name, "reason": f"{type(exc).__name__}: {exc}"})

    base_label_counts = Counter((r.subject_name, r.config_group) for r in parsed)
    used_labels: set[str] = set()
    loaded: list[LoadedSubjectReport] = []
    for item in parsed:
        rel, subject_id = item.run_dir_rel, item.subject_id
        subject_name, config_group = item.subject_name, item.config_group
        base_label = f"{subject_name} ({config_group})"
        if base_label_counts[(subject_name, config_group)] > 1:
            expected_prefix = f"{subject_id}__{config_group}__"
            tag = (
                rel[len(expected_prefix) :] if rel.startswith(expected_prefix) else rel
            )
            label = f"{base_label} [{tag}]"
            if label in used_labels:
                label = f"{base_label} [{rel}]"
        else:
            label = base_label
        if label in used_labels:
            suffix_num = 2
            while f"{label} #{suffix_num}" in used_labels:
                suffix_num += 1
            label = f"{label} #{suffix_num}"
        used_labels.add(label)

        loaded.append(replace(item, label=label))

    # Stable ordering: agent_memory first (baseline first), then competitors alphabetically.
    def _sort_key(item: LoadedSubjectReport) -> tuple[int, int, str, str, str]:
        is_comp = 0 if item.subject_type == "agent_memory" else 1
        is_base = 0 if "baseline" in item.config_group.lower() else 1
        return (is_comp, is_base, item.subject_id, item.config_group, item.run_dir_rel)

    loaded.sort(key=_sort_key)
    return loaded, skipped


def _pick_baseline_run(runs: Sequence[LoadedSubjectReport]) -> LoadedSubjectReport:
    for r in runs:
        if r.subject_type == "agent_memory" and "baseline" in r.config_group.lower():
            return r
    for r in runs:
        if r.subject_type == "agent_memory":
            return r
    return runs[0]


def _scores_equal(a: float | None, b: float | None) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= 1e-6


def _partition_latest_runs(
    runs: Sequence[LoadedSubjectReport],
    *,
    include_all_runs: bool = False,
) -> tuple[list[LoadedSubjectReport], list[dict[str, Any]]]:
    """Select the latest valid (preferring complete) run per (subject_id, config_group)."""
    if include_all_runs or len(runs) <= 1:
        return list(runs), []

    buckets: dict[tuple[str, str], list[LoadedSubjectReport]] = defaultdict(list)
    for r in runs:
        buckets[(r.subject_id, r.config_group)].append(r)

    winners: list[LoadedSubjectReport] = []
    archived_runs: list[tuple[LoadedSubjectReport, str]] = []
    for _key, items in buckets.items():
        if len(items) == 1:
            winners.append(items[0])
            continue
        ordered = sorted(
            items,
            key=lambda r: (1 if r.is_complete else 0, r.sort_ts, r.run_dir_rel),
        )
        winner = ordered[-1]
        winners.append(winner)
        for older in reversed(ordered[:-1]):
            reason = "已被当日更新运行替代" if older.is_complete else "未完成/部分失败"
            archived_runs.append((older, reason))

    # Re-assign clean labels for active winners (avoid redundant [tag] when unique now)
    base_counts: Counter[tuple[str, str]] = Counter(
        (r.subject_name, r.config_group) for r in winners
    )
    used_labels: set[str] = set()
    normalized_winners: list[LoadedSubjectReport] = []
    for r in winners:
        base_label = f"{r.subject_name} ({r.config_group})"
        if (
            base_counts[(r.subject_name, r.config_group)] == 1
            and base_label not in used_labels
        ):
            label = base_label
        else:
            label = r.label
            if label in used_labels:
                suffix = 2
                while f"{label} #{suffix}" in used_labels:
                    suffix += 1
                label = f"{label} #{suffix}"
        used_labels.add(label)
        normalized_winners.append(
            LoadedSubjectReport(
                run_dir_rel=r.run_dir_rel,
                label=label,
                subject_id=r.subject_id,
                subject_name=r.subject_name,
                subject_type=r.subject_type,
                config_group=r.config_group,
                selection_key=r.selection_key,
                selection_digest=r.selection_digest,
                primary_cutoff=r.primary_cutoff,
                report=r.report,
                report_json=r.report_json,
                report_md=r.report_md,
                report_html=r.report_html,
                sort_ts=r.sort_ts,
                is_complete=r.is_complete,
            )
        )

    def _sort_key(item: LoadedSubjectReport) -> tuple[int, int, str, str, str]:
        is_comp = 0 if item.subject_type == "agent_memory" else 1
        is_base = 0 if "baseline" in item.config_group.lower() else 1
        return (is_comp, is_base, item.subject_id, item.config_group, item.run_dir_rel)

    normalized_winners.sort(key=_sort_key)

    historical_rows: list[dict[str, Any]] = []
    for r, reason in sorted(
        archived_runs,
        key=lambda pair: (pair[0].sort_ts, pair[0].run_dir_rel),
        reverse=True,
    ):
        s1 = r.report["1_test_subject"]
        s4 = r.report["4_question_token_usage_by_stage"]["totals_by_stage"]
        acc = r.report["3_question_results_and_accuracy"]["overall_accuracy"]
        all_llm = _as_dict(s4.get("all_llm"))
        historical_rows.append(
            {
                "run_dir": r.run_dir_rel,
                "label": r.label,
                "subject_id": r.subject_id,
                "subject_name": r.subject_name,
                "subject_type": r.subject_type,
                "config_group": r.config_group,
                "commit": str(s1.get("commit", ""))[:12],
                "started_at": r.sort_ts,
                "is_complete": r.is_complete,
                "planned_questions": acc.get("planned_questions"),
                "succeeded_questions": acc.get("succeeded_questions"),
                "overall_mean_score_percent": acc.get("overall_mean_score_percent"),
                "llm_total_tokens": all_llm.get("total_tokens"),
                "total_wall_seconds": s1.get("total_wall_seconds"),
                "archive_reason": reason,
                "report_json": r.report_json,
                "report_md": r.report_md,
                "report_html": r.report_html,
            }
        )
    return normalized_winners, historical_rows


def _build_selection_group(
    selection_key: str,
    runs: Sequence[LoadedSubjectReport],
    *,
    prev_scores: Mapping[tuple[str, str, str], float],
    include_all_runs: bool = False,
    first_is_baseline: bool = False,
) -> dict[str, Any]:
    active_runs, historical_runs = _partition_latest_runs(
        runs, include_all_runs=include_all_runs
    )
    runs = active_runs
    baseline = runs[0] if first_is_baseline else _pick_baseline_run(runs)
    base_acc = baseline.report["3_question_results_and_accuracy"]["overall_accuracy"]
    base_mean_pct = base_acc.get("overall_mean_score_percent")
    base_planned = base_acc.get("planned_questions")
    base_succeeded = base_acc.get("succeeded_questions")
    baseline_is_complete = (
        _is_strict_int(base_planned)
        and _is_strict_int(base_succeeded)
        and base_planned > 0
        and base_succeeded == base_planned
    )

    # 1. Overview table
    overview_rows: list[dict[str, Any]] = []
    for run in runs:
        s1 = run.report["1_test_subject"]
        s4 = run.report["4_question_token_usage_by_stage"]["totals_by_stage"]
        s6 = run.report["6_cache_hit_rate_stats"]
        acc = run.report["3_question_results_and_accuracy"]["overall_accuracy"]
        planned = acc.get("planned_questions")
        succeeded = acc.get("succeeded_questions")
        is_complete = (
            _is_strict_int(planned)
            and _is_strict_int(succeeded)
            and planned > 0
            and succeeded == planned
        )
        mean_pct = acc.get("overall_mean_score_percent")
        delta_base = (
            _round_opt(float(mean_pct) - float(base_mean_pct), 2)
            if (
                run.run_dir_rel != baseline.run_dir_rel
                and run.primary_cutoff == baseline.primary_cutoff
                and is_complete
                and baseline_is_complete
                and _is_strict_number(mean_pct)
                and _is_strict_number(base_mean_pct)
            )
            else (0.0 if run.run_dir_rel == baseline.run_dir_rel else None)
        )
        prev_val = prev_scores.get((run.subject_id, run.config_group, selection_key))
        delta_prev = (
            _round_opt(float(mean_pct) - float(prev_val), 2)
            if (
                is_complete
                and _is_strict_number(mean_pct)
                and _is_strict_number(prev_val)
            )
            else None
        )
        all_llm = _as_dict(s4.get("all_llm"))
        all_embed = _as_dict(s4.get("all_embedding"))
        lc = _as_dict(s6.get("llm_cache"))
        ec = _as_dict(s6.get("embedding_cache"))
        overview_rows.append(
            {
                "run_dir": run.run_dir_rel,
                "label": run.label,
                "is_baseline": run.run_dir_rel == baseline.run_dir_rel,
                "subject_id": run.subject_id,
                "subject_name": run.subject_name,
                "subject_type": run.subject_type,
                "config_group": run.config_group,
                "commit": str(s1.get("commit", ""))[:12],
                "primary_cutoff": run.primary_cutoff,
                "planned_questions": planned,
                "succeeded_questions": succeeded,
                "is_complete": is_complete,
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

    # 2. Per-dataset & per-family accuracy matrix (primary cutoff)
    dataset_names: dict[str, str] = {}
    dataset_metrics: dict[str, str] = {}
    ds_scores_by_run: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for run in runs:
        acc = run.report["3_question_results_and_accuracy"]["overall_accuracy"]
        for ds in acc.get("by_dataset") or ():
            if not isinstance(ds, Mapping):
                continue
            src = str(ds.get("source_id", ""))
            if not src:
                continue
            dataset_names[src] = str(ds.get("dataset_name") or src)
            if ds.get("metric_name") and src not in dataset_metrics:
                dataset_metrics[src] = str(ds["metric_name"])
            ds_mean = ds.get("mean_score")
            ds_scores_by_run[src][run.label] = {
                "mean_score": ds_mean if _is_strict_number(ds_mean) else None,
                "mean_score_percent": _round_opt(
                    float(ds_mean) * 100.0 if _is_strict_number(ds_mean) else None,
                    2,
                ),
                "succeeded_questions": ds.get("succeeded_questions"),
                "planned_questions": ds.get("planned_questions"),
                "binary_correct": ds.get("binary_correct"),
                "binary_total": ds.get("binary_total"),
            }

    by_dataset_rows = []
    for src in sorted(dataset_names):
        base_ds = ds_scores_by_run[src].get(baseline.label, {})
        base_ds_pct = base_ds.get("mean_score_percent")
        per_subject = {}
        for run in runs:
            cell = dict(ds_scores_by_run[src].get(run.label) or {})
            pct = cell.get("mean_score_percent")
            cell["delta_vs_baseline_percent"] = (
                _round_opt(float(pct) - float(base_ds_pct), 2)
                if (
                    run.run_dir_rel != baseline.run_dir_rel
                    and run.is_complete
                    and baseline.is_complete
                    and _is_strict_number(pct)
                    and _is_strict_number(base_ds_pct)
                )
                else (0.0 if run.run_dir_rel == baseline.run_dir_rel else None)
            )
            per_subject[run.label] = cell
        by_dataset_rows.append(
            {
                "source_id": src,
                "dataset_name": dataset_names[src],
                "metric_name": dataset_metrics.get(src, ""),
                "per_subject": per_subject,
            }
        )

    # Collect primary-cutoff question rows per run (used for both family matrix & question diffs)
    family_scores: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    family_qids: dict[str, set[tuple[str, str]]] = defaultdict(set)
    question_meta: dict[tuple[str, str], dict[str, str]] = {}
    question_outcomes: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(
        dict
    )

    for run in runs:
        s3 = run.report["3_question_results_and_accuracy"]
        p_cutoff = run.primary_cutoff
        for q in s3.get("questions") or ():
            if not isinstance(q, Mapping):
                continue
            is_primary = q.get("is_primary_cutoff")
            if is_primary is not None:
                if not bool(is_primary):
                    continue
            elif q.get("top_k") != p_cutoff:
                continue
            src = str(q.get("source_id", ""))
            qid = str(q.get("query_id", ""))
            fam = str(q.get("canonical_family") or q.get("raw_family") or "unknown")
            if not qid:
                continue
            qkey = (src, qid)
            family_qids[fam].add(qkey)
            status = str(q.get("status", "unknown"))
            score = q.get("score")
            if status == "succeeded" and _is_strict_number(score):
                family_scores[fam][run.label].append(float(score))
            if qkey not in question_meta:
                q_text = str(q.get("question") or "").strip()
                q_one_line = q_text.replace("\n", " ")
                question_meta[qkey] = {
                    "source_id": src,
                    "dataset_name": str(
                        q.get("dataset_name") or dataset_names.get(src, src)
                    ),
                    "query_id": qid,
                    "canonical_family": fam,
                    "question": q_text,
                    "question_time": str(q.get("question_time") or ""),
                    "reference_answers": [
                        str(x) for x in (q.get("reference_answers") or ())
                    ],
                    "rubric_items": [str(x) for x in (q.get("rubric_items") or ())],
                    "gold_evidence": [],
                    "question_preview": (
                        q_one_line[:120] + "…" if len(q_one_line) > 120 else q_one_line
                    ),
                }
            ev_check = (
                q.get("evidence_check")
                if isinstance(q.get("evidence_check"), Mapping)
                else {}
            )
            if not question_meta[qkey]["gold_evidence"] and isinstance(
                ev_check.get("gold_items"), list
            ):
                question_meta[qkey]["gold_evidence"] = [
                    {
                        "event_id": str(g.get("event_id") or ""),
                        "session_id": str(g.get("session_id") or ""),
                        "timestamp": str(g.get("timestamp") or ""),
                        "text": str(g.get("text") or ""),
                    }
                    for g in ev_check["gold_items"]
                    if isinstance(g, Mapping)
                ]
            diag = q.get("diagnosis") if isinstance(q.get("diagnosis"), Mapping) else {}
            ev_hit = ""
            if (
                ev_check.get("gold_total")
                and ev_check.get("retrieved_hits") is not None
            ):
                rank_val = ev_check.get("first_gold_rank")
                ev_hit = (
                    f"{ev_check['retrieved_hits']}/{ev_check['gold_total']} (#{rank_val})"
                    if rank_val is not None
                    else f"{ev_check['retrieved_hits']}/{ev_check['gold_total']}"
                )
            raw_ctxs = (
                q.get("retrieved_contexts")
                if isinstance(q.get("retrieved_contexts"), list)
                else []
            )
            picked_ctxs: list[dict[str, Any]] = []
            for idx_c, c in enumerate(raw_ctxs, start=1):
                if not isinstance(c, Mapping):
                    continue
                r_num = _safe_rank(c.get("rank"), fallback=idx_c)
                if idx_c <= 3 or c.get("is_gold"):
                    picked_ctxs.append(
                        {
                            "rank": r_num,
                            "is_gold": bool(c.get("is_gold")),
                            "score": c.get("score"),
                            "timestamp": str(c.get("timestamp") or ""),
                            "content": str(c.get("content") or "")[:280],
                        }
                    )
            question_outcomes[qkey][run.label] = {
                "status": status,
                "score": _round_opt(float(score), 4)
                if _is_strict_number(score)
                else None,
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

    by_family_rows = []
    for fam in sorted(family_qids):
        per_subject = {}
        for run in runs:
            vals = family_scores[fam].get(run.label, [])
            mean_v = (sum(vals) / len(vals)) if vals else None
            per_subject[run.label] = {
                "succeeded_count": len(vals),
                "mean_score": _round_opt(mean_v, 4),
                "mean_score_percent": _round_opt(
                    mean_v * 100.0 if mean_v is not None else None, 2
                ),
            }
        by_family_rows.append(
            {
                "canonical_family": fam,
                "question_count": len(family_qids[fam]),
                "per_subject": per_subject,
            }
        )

    # 3. Per-stage token cost & duration comparison
    stage_rows = []
    for run in runs:
        tot = _as_dict(
            run.report["4_question_token_usage_by_stage"].get("totals_by_stage")
        )
        s5_doc = _as_dict(run.report.get("5_question_duration_by_stage"))
        s5_summary = _as_dict(s5_doc.get("summary"))
        dur = _as_dict(s5_summary.get("by_stage_seconds"))
        lp = _as_dict(s5_doc.get("latency_profile"))
        lw = _as_dict(lp.get("write"))
        lr = _as_dict(lp.get("retrieval"))
        le = _as_dict(lp.get("user_e2e"))
        run_wall = s5_summary.get("run_wall_seconds")
        stage_rows.append(
            {
                "label": run.label,
                "tokens_by_stage": {
                    stage: {
                        "total_tokens": _as_dict(tot.get(stage)).get("total_tokens", 0),
                        "logical_total_tokens": _as_dict(tot.get(stage)).get(
                            "logical_total_tokens", 0
                        ),
                        "embedding_tokens": _as_dict(tot.get(stage)).get(
                            "embedding_tokens", 0
                        ),
                        "upstream_requests": _as_dict(tot.get(stage)).get(
                            "upstream_requests", 0
                        ),
                    }
                    for stage in ("history_build", "retrieval", "answer", "judge")
                },
                "all_llm_total_tokens": _as_dict(tot.get("all_llm")).get(
                    "total_tokens", 0
                ),
                "all_llm_logical_tokens": _as_dict(tot.get("all_llm")).get(
                    "logical_total_tokens", 0
                ),
                "all_embedding_tokens": _as_dict(tot.get("all_embedding")).get(
                    "total_tokens", 0
                ),
                "run_wall_seconds": run_wall,
                "duration_by_stage_seconds": {
                    stage: {
                        "mean": _as_dict(dur.get(stage)).get("mean"),
                        "p50": _as_dict(dur.get(stage)).get("p50"),
                        "p90": _as_dict(dur.get(stage)).get("p90"),
                        "p95": _as_dict(dur.get(stage)).get("p95"),
                        "p99": _as_dict(dur.get(stage)).get("p99"),
                        "total": _as_dict(dur.get(stage)).get("total"),
                    }
                    for stage in (
                        "history_build",
                        "retrieval",
                        "answer",
                        "user_e2e",
                        "judge",
                        "query_total",
                    )
                },
                "latency_summary": {
                    "write_mode": lw.get("write_mode"),
                    "add_turn_p50_ms": _as_dict(lw.get("add_ack_ms")).get("p50"),
                    "add_turn_p95_ms": _as_dict(lw.get("add_ack_ms")).get("p95"),
                    "add_effective_turn_ms": lw.get("weighted_effective_turn_ms"),
                    "retrieval_p50_ms": _as_dict(lr.get("net_ms")).get("p50"),
                    "retrieval_p95_ms": _as_dict(lr.get("net_ms")).get("p95"),
                    "retrieval_local_p95_ms": _as_dict(lr.get("local_engine_ms")).get(
                        "p95"
                    ),
                    "user_e2e_p50_s": _as_dict(le.get("net_seconds")).get("p50"),
                    "user_e2e_p95_s": _as_dict(le.get("net_seconds")).get("p95"),
                },
            }
        )

    # 4. Cache comparison
    cache_rows = []
    for run in runs:
        s6 = run.report["6_cache_hit_rate_stats"]
        lc = _as_dict(s6.get("llm_cache"))
        ec = _as_dict(s6.get("embedding_cache"))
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
                "embed_batch_full_hit_rate_percent": ec.get(
                    "batch_full_hit_rate_percent"
                ),
                "embed_saved_items": ec.get("saved_items", 0),
            }
        )

    # 5. Per-question disagreement / win-loss diff
    diff_rows = []
    category_counts: Counter[str] = Counter()
    all_agree_count = 0

    for qkey in sorted(question_meta):
        meta = question_meta[qkey]
        per_sub = {
            run.label: question_outcomes[qkey].get(
                run.label,
                {
                    "status": "missing",
                    "score": None,
                    "passed": None,
                    "result_label": "未覆盖",
                    "actual_k": None,
                },
            )
            for run in runs
        }
        if len(runs) < 2:
            all_agree_count += 1
            continue

        first_item = per_sub[runs[0].label]
        unanimous = all(
            per_sub[r.label]["status"] == first_item["status"]
            and _scores_equal(per_sub[r.label]["score"], first_item["score"])
            for r in runs[1:]
        )
        if unanimous:
            all_agree_count += 1
            continue

        base_cell = per_sub[baseline.label]
        base_score = (
            float(base_cell["score"])
            if base_cell["status"] == "succeeded" and base_cell["score"] is not None
            else None
        )
        other_scores = [
            float(per_sub[r.label]["score"])
            for r in runs
            if r.run_dir_rel != baseline.run_dir_rel
            and per_sub[r.label]["status"] == "succeeded"
            and per_sub[r.label]["score"] is not None
        ]
        all_scores = [
            float(c["score"])
            for c in per_sub.values()
            if c["status"] == "succeeded" and c["score"] is not None
        ]
        max_s = max(all_scores) if all_scores else None
        min_s = min(all_scores) if all_scores else None
        spread = (
            _round_opt(max_s - min_s, 4)
            if max_s is not None and min_s is not None
            else None
        )

        # Classify relative to baseline:
        # baseline_loss = another subject achieved a strictly higher score (or succeeded while baseline failed)
        other_succeeded_better = bool(
            other_scores
            and (base_score is None or any(s > base_score + 1e-6 for s in other_scores))
        )
        baseline_better = bool(
            base_score is not None
            and any(
                (
                    per_sub[r.label]["status"] != "succeeded"
                    or per_sub[r.label]["score"] is None
                    or base_score > float(per_sub[r.label]["score"]) + 1e-6
                )
                for r in runs
                if r.run_dir_rel != baseline.run_dir_rel
            )
        )
        if other_succeeded_better:
            category = "baseline_loss"
        elif baseline_better:
            category = "baseline_win"
        else:
            category = "other_diff"

        category_counts[category] += 1
        diff_rows.append(
            {
                **meta,
                "category": category,
                "baseline_score": _round_opt(base_score, 4),
                "max_score": _round_opt(max_s, 4),
                "min_score": _round_opt(min_s, 4),
                "spread": spread,
                "per_subject": per_sub,
            }
        )

    # Sort diffs: baseline_loss first (largest spread first), then other_diff, then baseline_win.
    _cat_order = {"baseline_loss": 0, "other_diff": 1, "baseline_win": 2}
    diff_rows.sort(
        key=lambda row: (
            _cat_order.get(row["category"], 9),
            -(row["spread"] if row["spread"] is not None else -1.0),
            row["source_id"],
            row["query_id"],
        )
    )

    return {
        "selection_key": selection_key,
        "selection_digests": sorted(
            {r.selection_digest for r in runs if r.selection_digest}
        ),
        "subject_count": len(runs),
        "subject_labels": [r.label for r in runs],
        "baseline_label": baseline.label,
        "1_overview": overview_rows,
        "2_accuracy_matrix": {
            "by_dataset": by_dataset_rows,
            "by_family": by_family_rows,
        },
        "3_stage_cost_and_duration": stage_rows,
        "4_cache_comparison": cache_rows,
        "5_question_diffs": {
            "baseline_label": baseline.label,
            "total_questions": len(question_meta),
            "all_agree_count": all_agree_count,
            "diff_count": len(diff_rows),
            "baseline_loss_count": category_counts["baseline_loss"],
            "baseline_win_count": category_counts["baseline_win"],
            "other_diff_count": category_counts["other_diff"],
            "questions": diff_rows,
        },
        "historical_runs": historical_runs,
    }


def build_daily_summary(
    date_dir: str | Path,
    *,
    run_date: str | None = None,
    generated_at: str | None = None,
    include_all_runs: bool = False,
) -> dict[str, Any]:
    """Build the canonical daily multi-subject comparison summary for one date directory."""
    root = Path(date_dir).resolve()
    resolved_date = run_date or root.name
    now_iso = generated_at or datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")

    loaded, skipped = collect_date_subject_reports(root)
    prev_scores = (
        _load_previous_complete_scores(root.parent, before_date=resolved_date)
        if _DATE_DIR_RE.match(resolved_date)
        else {}
    )

    return _assemble_summary(loaded, skipped, resolved_date, now_iso, str(root), prev_scores, include_all_runs)


def build_task_comparison(tasks: Sequence[tuple[str, str, Path]]) -> dict[str, Any]:
    """Compare the two explicitly selected task reports, in selection order."""
    if len(tasks) != 2 or tasks[0][0] == tasks[1][0]:
        raise ValueError("请选择两个不同的任务")
    loaded = []
    compared = []
    for (ident, name, directory), role in zip(tasks, ("基线", "对照"), strict=True):
        if not re.fullmatch(r"[a-f0-9]{32}", ident):
            raise ValueError("无效的任务 ID")
        report = _read_subject_report(directory, ident)
        if not report.report_html:
            raise FileNotFoundError("任务尚未生成报告")
        loaded.append(replace(report, label=f"{role} · {report.label}",
                              report_html="/reports/" + report.report_html,
                              report_json="/reports/" + report.report_json,
                              report_md="/reports/" + report.report_md if report.report_md else None))
        compared.append({"id": ident, "name": name, "role": role})
    dates = [str(r.report["1_test_subject"].get("run_date") or r.sort_ts[:10]) for r in loaded]
    return _assemble_summary(loaded, [], " / ".join(dict.fromkeys(dates)),
                             datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"), "", {}, True, compared)


def _assemble_summary(loaded, skipped, resolved_date, now_iso, date_dir, prev_scores, include_all_runs, compared=()):
    grouped: dict[str, list[LoadedSubjectReport]] = defaultdict(list)
    split_digest = (bool(compared) and loaded[0].selection_key == loaded[1].selection_key
                    and loaded[0].selection_digest != loaded[1].selection_digest)
    split_cutoff = (bool(compared) and loaded[0].selection_key == loaded[1].selection_key
                    and loaded[0].primary_cutoff != loaded[1].primary_cutoff)
    for item in loaded:
        group_key = item.selection_key
        if split_digest:
            group_key += " · " + (item.selection_digest or "无样本摘要")
        if split_cutoff:
            group_key += f" · Top {item.primary_cutoff}"
        grouped[group_key].append(item)

    def _group_order(key: str) -> tuple[int, str]:
        if key == "daily-v1":
            return (0, key)
        if key.startswith("daily"):
            return (1, key)
        return (2, key)

    selection_groups = [
        _build_selection_group(
            sel_key,
            grouped[sel_key],
            prev_scores=prev_scores,
            include_all_runs=include_all_runs,
            first_is_baseline=bool(compared),
        )
        for sel_key in sorted(grouped, key=_group_order)
    ]

    active_runs_count = sum(g["subject_count"] for g in selection_groups)
    archived_runs_count = sum(
        len(g.get("historical_runs") or ()) for g in selection_groups
    )
    summary: dict[str, Any] = {
        "schema_version": DAILY_SUMMARY_SCHEMA_VERSION,
        "report_kind": DAILY_SUMMARY_KIND,
        "run_date": resolved_date,
        "generated_at": now_iso,
        "date_dir": date_dir,
        "total_subject_runs": len(loaded),
        "active_subject_runs": active_runs_count,
        "archived_subject_runs": archived_runs_count,
        "selection_group_count": len(selection_groups),
        "skipped_runs": skipped,
        "selection_groups": selection_groups,
    }
    if compared:
        summary["compared_tasks"] = compared
        if split_cutoff:
            summary["compared_cutoff_mismatch"] = True
    summary["summary_content_sha256"] = _canonical_sha256(summary)
    return summary


_TASK_FAMILY_LABELS = {
    **TASK_FAMILY_LABELS,
    "single_fact_recall": "单事实召回",
    "multi_fact_synthesis": "多事实综合",
    "inferential_reasoning": "推理判断",
    "ownership_attribution": "归属辨别",
    "contradiction_resolution": "矛盾消解",
    "forget_compliance": "遗忘指令遵循",
    "sensitive_protection": "敏感信息保护",
    "instruction_compliance": "指令遵循",
    "summarization": "摘要总结",
}

_METRIC_NAME_LABELS = {
    "longmemeval_accuracy": "LongMemEval 准确率",
    "locomo_accuracy": "LoCoMo 准确率",
    "locomo_f1": "LoCoMo F1",
    "beam_rubric_mean": "BEAM 要点均分",
    "beam_rubric_score": "BEAM 要点得分",
    "personamem_mcq_accuracy": "PersonaMem 选择题准确率",
    "personamem_open_ended_narrow_score": "PersonaMem 开放题得分",
    "groupmembench_accuracy": "GroupMemBench 准确率",
    "halumem_accuracy": "HaluMem 准确率",
    "lifebench_zh_score_points_ratio": "LifeBench 中文要点得分",
    "perltqa_zh_accuracy": "PerLTQA 中文准确率",
    "timlmembench_zh_accuracy": "TimlMemBench 中文准确率",
    "accuracy": "准确率",
    "llm_judge_accuracy": "大模型判分准确率",
}


def _fmt_task_family(family: Any) -> str:
    text = str(family or "").strip()
    if not text:
        return "—"
    return _TASK_FAMILY_LABELS.get(text, text)


def _fmt_metric_name(metric: Any) -> str:
    text = str(metric or "").strip()
    if not text:
        return "—"
    return _METRIC_NAME_LABELS.get(text, text)


def _cell_result_with_diag_md(cell: Mapping[str, Any]) -> str:
    res = str(cell.get("result_label") or "—")
    diag = cell.get("diagnosis") if isinstance(cell.get("diagnosis"), Mapping) else {}
    code = str(diag.get("code") or "")
    lbl = str(diag.get("label") or "")
    if code and code != "passed" and lbl:
        return f"{res}（{lbl}）"
    return res


def _cell_result_with_diag_html(cell: Mapping[str, Any]) -> str:
    raw_res = str(cell.get("result_label") or "—").strip()
    raw_status = str(cell.get("status") or "").strip()
    raw_score = cell.get("score")
    if raw_res == "对":
        res_html = '<span class="badge up">对</span>'
    elif raw_res == "错":
        res_html = '<span class="badge down">错</span>'
    elif raw_res in {"—", ""}:
        res_html = "—"
    elif raw_res.startswith("未完成(") or (raw_status and raw_status != "succeeded"):
        cls = (
            "down"
            if (
                raw_status in {"failed", "blocked"}
                or "(failed)" in raw_res
                or "(blocked)" in raw_res
            )
            else "warn"
        )
        res_html = f'<span class="badge {cls}">{escape(raw_res)}</span>'
    else:
        num: float | None = None
        if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
            num = float(raw_score)
        else:
            try:
                num = float(raw_res)
            except ValueError:
                num = None
        if num is not None and math.isfinite(num):
            formatted = f"{num:.3f}"
            if num >= 1.0 - 1e-6:
                res_html = f'<span class="badge up" title="连续评分满分">满分 {escape(formatted)}</span>'
            elif num > 1e-6:
                res_html = f'<span class="badge warn" title="连续评分部分得分">部分 {escape(formatted)}</span>'
            elif num < -1e-6:
                res_html = f'<span class="badge down" title="连续评分负相关/未通过">负分 {escape(formatted)}</span>'
            else:
                res_html = f'<span class="badge down" title="连续评分零分">零分 {escape(formatted)}</span>'
        else:
            res_html = f'<span class="badge flat">{escape(raw_res)}</span>'
    diag = cell.get("diagnosis") if isinstance(cell.get("diagnosis"), Mapping) else {}
    code = str(diag.get("code") or "")
    lbl = str(diag.get("label") or "")
    if code and code != "passed" and lbl:
        cls = (
            "down"
            if code in {"runtime_error", "extraction_loss", "retrieval_miss"}
            else "warn"
        )
        return f'<span class="cell-outcome">{res_html}<span class="badge {cls}">{escape(lbl)}</span></span>'
    return f'<span class="cell-outcome">{res_html}</span>'


_FINAL_ANSWER_LABEL_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s*)?(?:\*\*)?(?:final\s+answer|answer|最终答案|答案)(?:\*\*)?\s*[:：][ \t]*",
    re.IGNORECASE,
)


def _extract_final_answer(model_answer: str) -> tuple[str, bool]:
    text = (model_answer or "").strip()
    if not text:
        return "", False
    matches = list(_FINAL_ANSWER_LABEL_RE.finditer(text))
    for match in reversed(matches):
        tail = text[match.end() :].strip()
        if tail:
            has_cot = match.start() > 20 or len(text) > len(tail) + 40
            return tail, has_cot
    return text, False


def _question_time_label(source_id: str) -> str:
    return "会话起始时间" if source_id == "locomo_refined" else "提问时间"


def _md_code_fence(text: str, lang: str = "text") -> list[str]:
    runs = re.findall(r"`+", text or "")
    fence = "`" * max(3, max((len(r) for r in runs), default=0) + 1)
    return [f"{fence}{lang}", text, fence]


def _md_inline(value: Any) -> str:
    return escape(re.sub(r"[\r\n]+", " ", str(value or "")).strip(), quote=False)


def _render_diff_details_md(
    questions: Sequence[Mapping[str, Any]],
    labels: Sequence[str],
    *,
    group_idx: int = 1,
    max_items: int = 50,
) -> tuple[list[str], set[int]]:
    if not questions:
        return [], set()
    out: list[str] = ["", "#### 差异题逐题根因对照", ""]
    anchored: set[int] = set()
    for q_idx, q in enumerate(questions[:max_items], start=1):
        anchored.add(q_idx)
        out.append(f'<a id="diff-g{group_idx}-{q_idx}"></a>')
        out.append("<details>")
        q_prev = re.sub(r"[\r\n]+", " ", str(q.get("question_preview") or "")).strip()
        out.append(
            f"<summary><strong>{escape(_diff_category_label(q['category']))}</strong>"
            f" · {escape(str(q['dataset_name']))}"
            f" · <code>{escape(str(q['query_id']))}</code>"
            f" · {escape(_fmt_task_family(q['canonical_family']))}"
            f" — {escape(q_prev or '—')}</summary>"
        )
        out.append("")
        q_time = (
            f"（{_question_time_label(str(q.get('source_id') or ''))}：`{_md_inline(q['question_time'])}`）"
            if q.get("question_time")
            else ""
        )
        out.append(
            f"- **题干**{q_time}：{_md_inline(q.get('question') or q.get('question_preview')) or '—'}"
        )
        if q.get("reference_answers"):
            out.append(
                f"- **标准答案**：{' / '.join(_md_inline(x) for x in q['reference_answers'])}"
            )
        if q.get("rubric_items"):
            out.append(
                f"- **评分要点**：{'；'.join(_md_inline(x) for x in q['rubric_items'])}"
            )
        for g in q.get("gold_evidence") or ():
            gid = g.get("event_id") or g.get("session_id") or "—"
            gts = f" [{_md_inline(g['timestamp'])}]" if g.get("timestamp") else ""
            out.append(
                f"- **标准证据** `{gid}`{gts}：{_md_inline(g.get('text')) or '—'}"
            )
        for lbl in labels:
            cell = q["per_subject"].get(lbl) or {}
            diag = (
                cell.get("diagnosis")
                if isinstance(cell.get("diagnosis"), Mapping)
                else {}
            )
            ev_str = (
                f" · 证据命中 {cell['evidence_hit']}"
                if cell.get("evidence_hit")
                else ""
            )
            diag_str = (
                f" · **{_md_inline(diag.get('label'))}**：{_md_inline(diag.get('reason'))}"
                if diag.get("code") and diag.get("code") != "passed"
                else ""
            )
            out.append("")
            out.append(
                f"**{lbl}**：结果 `{cell.get('result_label', '—')}`{ev_str}{diag_str}"
            )
            raw_ans = str(cell.get("model_answer") or "")
            final_ans, has_cot = _extract_final_answer(raw_ans)
            if final_ans:
                out.append(f"- 最终答案：{_md_inline(final_ans)}")
            if cell.get("judge_rationale"):
                out.append(f"- 判分理由：{_md_inline(cell['judge_rationale'])}")
            if cell.get("error"):
                out.append(f"- 报错：`{_md_inline(cell['error'])}`")
            if raw_ans and has_cot:
                ans_text = raw_ans[:600] + "…" if len(raw_ans) > 600 else raw_ans
                out.extend(_md_code_fence(ans_text, "text"))
            for c in cell.get("top_contexts") or ():
                star = "★" if c.get("is_gold") else "•"
                c_ts = str(c.get("timestamp") or "")
                c_content = str(c.get("content") or "")
                ts_s = (
                    f"[{_md_inline(c_ts)}] "
                    if c_ts and not _context_already_has_timestamp(c_ts, c_content)
                    else ""
                )
                out.append(f"  - {star} #{c.get('rank')} {ts_s}{_md_inline(c_content)}")
        out.extend(["", f"[↑ 返回差异题聚焦](#g{group_idx}-s5)", "", "</details>", ""])
    if len(questions) > max_items:
        out.append(
            f"> 其余 {len(questions) - max_items} 道差异题详见 `daily-summary.json`。"
        )
    return out, anchored


def _render_diff_detail_body_html(
    q: Mapping[str, Any],
    labels: Sequence[str],
    base_label: str,
) -> str:
    q_time_tag = (
        f' <span class="muted">（{_question_time_label(str(q.get("source_id") or ""))}：<code>{escape(str(q["question_time"]))}</code>）</span>'
        if q.get("question_time")
        else ""
    )
    meta_parts = [
        f"<div class='kv-row'><div class='kv-k'>题干</div><div class='kv-v'>{escape(str(q.get('question') or q.get('question_preview') or '—'))}{q_time_tag}</div></div>"
    ]
    if q.get("reference_answers"):
        meta_parts.append(
            f"<div class='kv-row'><div class='kv-k'>标准答案</div><div class='kv-v'><strong>{escape(' / '.join(q['reference_answers']))}</strong></div></div>"
        )
    if q.get("rubric_items"):
        li_html = "".join(f"<li>{escape(str(r))}</li>" for r in q["rubric_items"])
        meta_parts.append(
            f"<div class='kv-row'><div class='kv-k'>评分要点</div><div class='kv-v'><ul class='compact-list'>{li_html}</ul></div></div>"
        )
    if q.get("gold_evidence"):
        gold_li = "".join(
            f"<li><code>{escape(str(g.get('event_id') or g.get('session_id') or '—'))}</code>"
            + (
                f" <code>{escape(str(g['timestamp']))}</code>"
                if g.get("timestamp")
                else ""
            )
            + f"：{escape(str(g.get('text') or '—'))}</li>"
            for g in q["gold_evidence"]
        )
        meta_parts.append(
            f"<div class='kv-row'><div class='kv-k'>标准证据</div><div class='kv-v'><ul class='compact-list'>{gold_li}</ul></div></div>"
        )

    sub_cards = []
    for lbl in labels:
        cell = q["per_subject"].get(lbl) or {}
        diag = (
            cell.get("diagnosis") if isinstance(cell.get("diagnosis"), Mapping) else {}
        )
        is_base = lbl == base_label
        base_tag = ' <span class="badge base">基线</span>' if is_base else ""
        ev_tag = (
            f' <span class="muted">证据命中：{escape(str(cell["evidence_hit"]))}</span>'
            if cell.get("evidence_hit")
            else ""
        )
        reason_html = (
            f"<div class='sub-reason'>{escape(str(diag.get('reason') or ''))}</div>"
            if diag.get("code") and diag.get("code") != "passed" and diag.get("reason")
            else ""
        )
        judge_html = (
            f"<div class='sub-meta'><strong>判分理由：</strong>{escape(str(cell['judge_rationale']))}</div>"
            if cell.get("judge_rationale")
            else ""
        )
        err_html = (
            f"<div class='sub-meta'><strong>报错：</strong><code>{escape(str(cell['error']))}</code></div>"
            if cell.get("error")
            else ""
        )
        raw_ans = str(cell.get("model_answer") or "")
        final_ans, has_cot = _extract_final_answer(raw_ans)
        if final_ans:
            ans_html = f"<div class='final-ans'><strong>最终答案：</strong>{_render_inline_bold_html(final_ans)}</div>"
            if has_cot:
                ans_html += (
                    f"<details class='sub-details'><summary>展开完整作答推理（{len(raw_ans)} 字）</summary>"
                    f"<pre class='ans' style='margin-top:6px'>{escape(raw_ans)}</pre></details>"
                )
        else:
            ans_html = "<div class='muted'>（无作答文本）</div>"
        ctx_li = ""
        if cell.get("top_contexts"):
            items_parts = []
            for c in cell["top_contexts"]:
                li_cls = "gold-item" if c.get("is_gold") else ""
                gold_badge = (
                    '<span class="badge up">★ 金标</span> ' if c.get("is_gold") else ""
                )
                c_ts = str(c.get("timestamp") or "")
                c_content = str(c.get("content") or "")
                ts_html = (
                    f" <code>{escape(c_ts)}</code>"
                    if c_ts and not _context_already_has_timestamp(c_ts, c_content)
                    else ""
                )
                items_parts.append(
                    f'<li class="{li_cls}">{gold_badge}'
                    f"<strong>#{escape(str(c.get('rank')))}</strong>"
                    f"{ts_html} {escape(c_content)}</li>"
                )
            items_html = "".join(items_parts)
            ctx_li = (
                f"<details class='sub-details'><summary>关键召回片段（{len(cell['top_contexts'])} 条）</summary>"
                f"<ul class='ctx-list'>{items_html}</ul></details>"
            )
        sub_cards.append(
            f"<div class='cmp-card'>"
            f"<div class='cmp-head'>"
            f"<div class='cmp-title'><strong>{escape(lbl)}</strong>{base_tag}</div>"
            f"<div class='cmp-status'>{_cell_result_with_diag_html(cell)}{ev_tag}</div>"
            f"</div>"
            f"{reason_html}{judge_html}{err_html}{ans_html}{ctx_li}"
            f"</div>"
        )

    return (
        f'<div class="diag-body">'
        f'<div class="kv-grid">{"".join(meta_parts)}</div>'
        f'<div class="cmp-grid">{"".join(sub_cards)}</div>'
        f"</div>"
    )


def _diff_category_label(category: str) -> str:
    return {
        "baseline_loss": "基线落后（需关注）",
        "baseline_win": "基线领先",
        "other_diff": "其他差异",
    }.get(category, category)


def render_daily_summary_markdown(summary: Mapping[str, Any]) -> str:
    """Render the multi-subject daily summary report as Markdown."""
    active_cnt = summary.get("active_subject_runs", summary["total_subject_runs"])
    archived_cnt = summary.get("archived_subject_runs", 0)
    runs_desc = (
        f"主对比 {active_cnt} 份最新有效报告（另归档同日历史/未完成 {archived_cnt} 份，共 {summary['total_subject_runs']} 份）"
        if archived_cnt
        else f"共 {summary['total_subject_runs']} 份评测报告"
    )
    lines: list[str] = [
        f"# 每日评测汇总报告 — {summary['run_date']}",
        "",
        f"> 评测日期：{summary['run_date']} | 生成时间：{summary['generated_at']} | {runs_desc} / {summary['selection_group_count']} 个样本集分组 | 校验摘要：`{summary['summary_content_sha256'][:12]}`",
        "",
    ]

    if summary.get("skipped_runs"):
        lines.append("> [!WARNING]")
        lines.append(
            f"> 跳过 {len(summary['skipped_runs'])} 份损坏或不可读的报告："
            + ", ".join(
                f"`{item['run_dir']}`（{item['reason']}）"
                for item in summary["skipped_runs"]
            )
        )
        lines.append("")

    groups = summary.get("selection_groups") or []
    if not groups:
        lines.append("当日尚无可用的评测报告。")
        lines.append("")
        return "\n".join(lines)

    for g_idx, group in enumerate(groups, start=1):
        sel_key = group["selection_key"]
        labels = group["subject_labels"]
        base_label = group["baseline_label"]
        lines.extend(
            [
                f"## 样本集：`{sel_key}`",
                "",
                f"> 参与对比对象数：{group['subject_count']} | 对比基线：**{base_label}**",
                "",
                "### 1. 当日总览对比",
                "",
            ]
        )
        lines.extend(
            _md_table(
                [
                    "测试对象（配置组）",
                    "类型",
                    "代码版本",
                    "完成题数",
                    "总正确率",
                    "较基线",
                    "较上次",
                    "对错题正确率",
                    "按点打分均分",
                    "LLM Token",
                    "Embedding Token",
                    "总耗时（秒）",
                    "LLM 缓存",
                    "Embedding 缓存",
                    "详细报告",
                ],
                [
                    [
                        f"**{row['label']}**" if row["is_baseline"] else row["label"],
                        "自研" if row["subject_type"] == "agent_memory" else "竞品",
                        f"`{row['commit']}`" if row["commit"] else "—",
                        f"{row.get('succeeded_questions', 0)}/{row.get('planned_questions', 0)}",
                        _fmt_pct(row.get("overall_mean_score_percent")),
                        "基线"
                        if row["is_baseline"]
                        else _fmt_pct(
                            row.get("delta_vs_baseline_percent"), signed=True
                        ),
                        _fmt_pct(row.get("delta_vs_prev_percent"), signed=True),
                        f"{row['binary_correct']}/{row['binary_total']}（{_fmt_pct(row.get('binary_accuracy_percent'))}）"
                        if row.get("binary_total")
                        else "—",
                        _fmt_num(row.get("continuous_mean_score"), digits=4),
                        _fmt_num(row.get("llm_total_tokens")),
                        _fmt_num(row.get("embedding_total_tokens")),
                        _fmt_num(row.get("total_wall_seconds"), digits=1),
                        _fmt_pct(row.get("llm_cache_hit_rate_percent")),
                        _fmt_pct(row.get("embedding_cache_hit_rate_percent")),
                        " · ".join(
                            part
                            for part in (
                                f"[HTML]({row['report_html']})"
                                if row.get("report_html")
                                else "",
                                f"[MD]({row['report_md']})"
                                if row.get("report_md")
                                else "",
                                f"[JSON]({row['report_json']})"
                                if row.get("report_json")
                                else "",
                            )
                            if part
                        )
                        or "—",
                    ]
                    for row in group["1_overview"]
                ],
            )
        )

        # Section 2: Accuracy matrix
        acc_m = group["2_accuracy_matrix"]
        lines.extend(
            ["", "### 2. 分数据集 & 分题型得分矩阵", "", "#### 按数据集对比", ""]
        )
        lines.extend(
            _md_table(
                ["数据集", "评分指标", *labels],
                [
                    [
                        ds["dataset_name"],
                        _fmt_metric_name(ds["metric_name"]),
                        *[
                            (
                                f"{_fmt_pct(ds['per_subject'][lbl].get('mean_score_percent'))}"
                                + (
                                    f"（{_fmt_pct(ds['per_subject'][lbl].get('delta_vs_baseline_percent'), signed=True)}）"
                                    if lbl != base_label
                                    and ds["per_subject"][lbl].get(
                                        "delta_vs_baseline_percent"
                                    )
                                    is not None
                                    else ""
                                )
                            )
                            for lbl in labels
                        ],
                    ]
                    for ds in acc_m["by_dataset"]
                ],
            )
        )
        lines.extend(["", "#### 按题型对比", ""])
        lines.extend(
            _md_table(
                ["题型", "题数", *labels],
                [
                    [
                        _fmt_task_family(fam["canonical_family"]),
                        fam["question_count"],
                        *[
                            _fmt_pct(fam["per_subject"][lbl].get("mean_score_percent"))
                            for lbl in labels
                        ],
                    ]
                    for fam in acc_m["by_family"]
                ],
            )
        )

        # Section 3: Stage tokens & duration
        lines.extend(["", "### 3. 分阶段 Token 消耗与耗时对比", ""])
        lines.extend(
            _md_table(
                [
                    "测试对象（配置组）",
                    "记忆构建 Token",
                    "记忆检索 Token",
                    "答案生成 Token",
                    "自动判分 Token",
                    "LLM Token（实际 / 含缓存等效）",
                    "Embedding Token",
                    "整轮耗时（秒）",
                    "写入 P50/P95（ms/turn）",
                    "检索 P50/P95（ms，本地 P95）",
                    "用户 E2E P50/P95（秒）",
                    "记忆构建均值（秒）",
                    "单题查询 P50/P95（秒）",
                ],
                [
                    [
                        row["label"],
                        _fmt_num(
                            row["tokens_by_stage"]["history_build"]["total_tokens"]
                        ),
                        _fmt_num(row["tokens_by_stage"]["retrieval"]["total_tokens"]),
                        _fmt_num(row["tokens_by_stage"]["answer"]["total_tokens"]),
                        _fmt_num(row["tokens_by_stage"]["judge"]["total_tokens"]),
                        f"{_fmt_num(row['all_llm_total_tokens'])} / {_fmt_num(row['all_llm_logical_tokens'])}",
                        _fmt_num(row["all_embedding_tokens"]),
                        _fmt_num(row["run_wall_seconds"], digits=1),
                        (
                            f"{_fmt_num(_as_dict(row.get('latency_summary')).get('add_turn_p50_ms'), digits=1)} / {_fmt_num(_as_dict(row.get('latency_summary')).get('add_turn_p95_ms'), digits=1)}"
                            + (
                                f" (异步均摊 {_fmt_num(_as_dict(row.get('latency_summary')).get('add_effective_turn_ms'), digits=1)})"
                                if _as_dict(row.get("latency_summary")).get("write_mode") == "async"
                                else ""
                            )
                        ),
                        f"{_fmt_num(_as_dict(row.get('latency_summary')).get('retrieval_p50_ms'), digits=1)} / {_fmt_num(_as_dict(row.get('latency_summary')).get('retrieval_p95_ms'), digits=1)} (本地 {_fmt_num(_as_dict(row.get('latency_summary')).get('retrieval_local_p95_ms'), digits=1)})",
                        f"{_fmt_num(_as_dict(row.get('latency_summary')).get('user_e2e_p50_s'), digits=2)} / {_fmt_num(_as_dict(row.get('latency_summary')).get('user_e2e_p95_s'), digits=2)}",
                        _fmt_num(
                            row["duration_by_stage_seconds"]["history_build"]["mean"],
                            digits=2,
                        ),
                        f"{_fmt_num(row['duration_by_stage_seconds']['query_total']['p50'], digits=2)} / {_fmt_num(row['duration_by_stage_seconds']['query_total']['p95'] if row['duration_by_stage_seconds']['query_total'].get('p95') is not None else row['duration_by_stage_seconds']['query_total']['p90'], digits=2)}",
                    ]
                    for row in group["3_stage_cost_and_duration"]
                ],
            )
        )

        # Section 4: Cache comparison
        lines.extend(["", "### 4. LLM 缓存与 Embedding 缓存命中率对比", ""])
        lines.extend(
            _md_table(
                [
                    "测试对象（配置组）",
                    "LLM 命中 / 查询",
                    "LLM 命中率",
                    "LLM 节省 Token",
                    "Embedding 命中 / 查询（条）",
                    "Embedding 按条命中率",
                    "Embedding 整批命中率",
                ],
                [
                    [
                        row["label"],
                        f"{_fmt_num(row['llm_hits'])} / {_fmt_num(row['llm_lookups'])}",
                        _fmt_pct(row["llm_hit_rate_percent"]),
                        _fmt_num(row["llm_saved_tokens"]),
                        f"{_fmt_num(row['embed_item_hits'])} / {_fmt_num(row['embed_item_lookups'])}",
                        _fmt_pct(row["embed_item_hit_rate_percent"]),
                        _fmt_pct(row["embed_batch_full_hit_rate_percent"]),
                    ]
                    for row in group["4_cache_comparison"]
                ],
            )
        )

        # Section 5: Disagreement focus
        diffs = group["5_question_diffs"]
        lines.extend(
            [
                "",
                f'<a id="g{g_idx}-s5"></a>',
                "### 5. 差异题聚焦",
                "",
                f"> 共 {diffs['total_questions']} 题：结果一致 {diffs['all_agree_count']} 题，存在差异 **{diffs['diff_count']}** 题"
                f"（**基线落后 {diffs['baseline_loss_count']} 题** · 基线领先 {diffs['baseline_win_count']} 题 · 其他差异 {diffs['other_diff_count']} 题；基准：**{diffs['baseline_label']}**）",
                "",
            ]
        )
        if diffs["questions"]:
            diff_detail_md, anchored_diffs = _render_diff_details_md(
                diffs["questions"], labels, group_idx=g_idx
            )
            lines.extend(
                _md_table(
                    ["类别", "数据集", "题目 ID", "题型", *labels, "题干预览"],
                    [
                        [
                            (
                                f"[{_diff_category_label(q['category'])}](#diff-g{g_idx}-{q_idx})"
                                if q_idx in anchored_diffs
                                else _diff_category_label(q["category"])
                            ),
                            q["dataset_name"],
                            f"`{q['query_id']}`",
                            _fmt_task_family(q["canonical_family"]),
                            *[
                                _cell_result_with_diag_md(q["per_subject"][lbl])
                                for lbl in labels
                            ],
                            q["question_preview"] or "—",
                        ]
                        for q_idx, q in enumerate(diffs["questions"], start=1)
                    ],
                )
            )
            lines.extend(diff_detail_md)
        else:
            lines.append(
                "当前分组内各测试对象在全部题目上的结果完全一致（或仅含 1 个测试对象）。"
            )

        hist_runs = group.get("historical_runs") or []
        if hist_runs:
            lines.extend(
                [
                    "",
                    "<details>",
                    f"<summary>当日历史 / 未完成运行记录（共 {len(hist_runs)} 次，点击展开）</summary>",
                    "",
                ]
            )
            lines.extend(
                _md_table(
                    [
                        "运行目录",
                        "测试对象（配置组）",
                        "代码版本",
                        "开始时间",
                        "完成题数",
                        "总正确率",
                        "LLM Token",
                        "总耗时（秒）",
                        "归档原因",
                        "详细报告",
                    ],
                    [
                        [
                            f"`{h['run_dir']}`",
                            f"{h.get('subject_name') or h.get('subject_id')} ({h.get('config_group')})"
                            if h.get("config_group")
                            else str(h.get("subject_name") or h["label"]),
                            f"`{h['commit']}`" if h.get("commit") else "—",
                            f"`{h['started_at']}`" if h.get("started_at") else "—",
                            f"{h.get('succeeded_questions', 0)}/{h.get('planned_questions', 0)}",
                            _fmt_pct(h.get("overall_mean_score_percent")),
                            _fmt_num(h.get("llm_total_tokens")),
                            _fmt_num(h.get("total_wall_seconds"), digits=1),
                            h.get("archive_reason") or "—",
                            " · ".join(
                                part
                                for part in (
                                    f"[HTML]({h['report_html']})"
                                    if h.get("report_html")
                                    else "",
                                    f"[MD]({h['report_md']})"
                                    if h.get("report_md")
                                    else "",
                                    f"[JSON]({h['report_json']})"
                                    if h.get("report_json")
                                    else "",
                                )
                                if part
                            )
                            or "—",
                        ]
                        for h in hist_runs
                    ],
                )
            )
            lines.extend(["", "</details>"])

        if g_idx < len(groups):
            lines.extend(["", "---", ""])
        else:
            lines.append("")

    return "\n".join(lines)


def _delta_badge(val: float | None, *, is_baseline: bool = False) -> str:
    if is_baseline:
        return '<span class="badge base">基线</span>'
    if val is None:
        return "—"
    cls = "up" if val > 0 else ("down" if val < 0 else "flat")
    return f'<span class="badge {cls}">{escape(_fmt_pct(val, signed=True))}</span>'


def render_daily_summary_html(summary: Mapping[str, Any]) -> str:
    """Render the self-contained offline HTML daily multi-subject comparison report."""
    groups = summary.get("selection_groups") or []
    tasks = summary.get("compared_tasks") or []
    title = "任务报告对比" if tasks else "每日评测汇总报告"
    overview_title = "任务总览对比" if tasks else "当日总览对比"
    task_links = ""
    if tasks:
        task_links = "".join(
            f'<p class="meta">{t["role"]}任务 · <a href="/reports/{escape(t["id"])}/{REPORT_HTML_NAME}">'
            f'{escape(t["name"])} · <code>{escape(t["id"])}</code></a></p>' for t in tasks
        )
        cutoff_mismatch = bool(summary.get("compared_cutoff_mismatch"))
        if len(tasks) == 2 and not cutoff_mismatch:
            task_links += (
                f'<p class="meta"><a href="/diffs/{escape(tasks[0]["id"])}/{escape(tasks[1]["id"])}">'
                "切换至同题配对 Diff（根因迁移矩阵 + 配对时延门禁）↗</a></p>"
            )
        if cutoff_mismatch:
            task_links += '<p class="note">两个任务的主评测 Top K 不同，以下分组展示各自指标（不直接做跨 Top K 逐题相减）。</p>'
        elif len(groups) > 1:
            task_links += '<p class="note">两个任务的样本集不同，以下分组展示各自的指标。</p>'
    footer_links = (
        (
            '<a href="/#/tasks">返回任务管理</a>'
            + (
                f' · <a href="/diffs/{escape(tasks[0]["id"])}/{escape(tasks[1]["id"])}">同题配对 Diff</a>'
                if len(tasks) == 2 and not summary.get("compared_cutoff_mismatch")
                else ""
            )
        )
        if tasks
        else '<a href="daily-summary.json">数据文件 (JSON)</a> · <a href="daily-summary.md">Markdown 版本</a> · '
        '<a href="daily-suite-index.md">当日报告目录</a>'
    )
    sections_html: list[str] = []

    for g_idx, group in enumerate(groups, start=1):
        sel_key = group["selection_key"]
        labels = group["subject_labels"]
        base_label = group["baseline_label"]
        overview = group["1_overview"]
        diffs = group["5_question_diffs"]

        complete_scored = [
            r
            for r in overview
            if r.get("is_complete")
            and _is_strict_number(r.get("overall_mean_score_percent"))
        ]
        score_pool = complete_scored or [
            r
            for r in overview
            if _is_strict_number(r.get("overall_mean_score_percent"))
        ]
        best_row = max(
            score_pool,
            key=lambda r: float(r["overall_mean_score_percent"]),
            default=None,
        )
        base_row = next((r for r in overview if r["is_baseline"]), overview[0])
        cards = [
            ("样本集", sel_key, f"共 {group['subject_count']} 个配置组参与对比"),
            (
                "基线总正确率",
                _fmt_pct(base_row.get("overall_mean_score_percent")),
                base_label,
            ),
            (
                "最高正确率" if tasks else "当日最高正确率",
                _fmt_pct(best_row.get("overall_mean_score_percent"))
                if best_row
                else "—",
                best_row["label"] if best_row else "—",
            ),
            (
                "差异题 / 基线落后",
                f"{diffs['diff_count']} / {diffs['baseline_loss_count']}",
                f"共 {diffs['total_questions']} 题 · 基线领先 {diffs['baseline_win_count']} 题",
            ),
        ]
        cards_html = (
            '<div class="cards">'
            + "".join(
                f'<div class="card"><div class="label">{escape(lbl)}</div>'
                f'<div class="val">{escape(str(val))}</div>'
                f'<div class="sub">{escape(str(sub))}</div></div>'
                for lbl, val, sub in cards
            )
            + "</div>"
        )

        t1 = _html_table(
            [
                "测试对象（配置组）",
                "类型",
                "代码版本",
                "完成\n题数",
                "总正确率",
                "较基线",
                "较上次",
                "对错题\n正确率",
                "按点打分\n均分",
                "LLM\nToken",
                "Embedding\nToken",
                "总耗时\n（秒）",
                "LLM\n缓存",
                "Embedding\n缓存",
                "详细报告",
            ],
            [
                [
                    f"<strong>{escape(r['label'])}</strong>"
                    if r["is_baseline"]
                    else escape(r["label"]),
                    "自研" if r["subject_type"] == "agent_memory" else "竞品",
                    f"<code>{escape(r['commit'])}</code>" if r["commit"] else "—",
                    escape(
                        f"{r.get('succeeded_questions', 0)}/{r.get('planned_questions', 0)}"
                    ),
                    escape(_fmt_pct(r.get("overall_mean_score_percent"))),
                    _delta_badge(
                        r.get("delta_vs_baseline_percent"),
                        is_baseline=r["is_baseline"],
                    ),
                    _delta_badge(r.get("delta_vs_prev_percent")),
                    escape(
                        f"{r['binary_correct']}/{r['binary_total']}（{_fmt_pct(r.get('binary_accuracy_percent'))}）"
                        if r.get("binary_total")
                        else "—"
                    ),
                    escape(_fmt_num(r.get("continuous_mean_score"), digits=4)),
                    escape(_fmt_num(r.get("llm_total_tokens"))),
                    escape(_fmt_num(r.get("embedding_total_tokens"))),
                    escape(_fmt_num(r.get("total_wall_seconds"), digits=1)),
                    escape(_fmt_pct(r.get("llm_cache_hit_rate_percent"))),
                    escape(_fmt_pct(r.get("embedding_cache_hit_rate_percent"))),
                    " · ".join(
                        link
                        for link in (
                            f'<a href="{escape(r["report_html"])}" target="_blank" rel="noopener noreferrer">HTML</a>'
                            if r.get("report_html")
                            else "",
                            f'<a href="{escape(r["report_md"])}" target="_blank" rel="noopener noreferrer">MD</a>'
                            if r.get("report_md")
                            else "",
                            f'<a href="{escape(r["report_json"])}" target="_blank" rel="noopener noreferrer">JSON</a>'
                            if r.get("report_json")
                            else "",
                        )
                        if link
                    )
                    or "—",
                ]
                for r in overview
            ],
            col_classes=[
                "col-sticky",
                "col-nowrap",
                "col-nowrap",
                "num",
                "num",
                "num",
                "num",
                "num",
                "num",
                "num",
                "num",
                "num",
                "num",
                "num",
                "col-nowrap",
            ],
            table_class="wide-table",
        )

        acc_m = group["2_accuracy_matrix"]
        t2_ds = _html_table(
            [
                '<th class="col-nowrap">数据集</th>',
                '<th class="col-nowrap">评分指标</th>',
                *(_subject_th_html(lbl, extra_class="num") for lbl in labels),
            ],
            [
                [
                    escape(ds["dataset_name"]),
                    escape(_fmt_metric_name(ds["metric_name"])),
                    *[
                        escape(
                            _fmt_pct(ds["per_subject"][lbl].get("mean_score_percent"))
                        )
                        + (
                            " "
                            + _delta_badge(
                                ds["per_subject"][lbl].get("delta_vs_baseline_percent")
                            )
                            if lbl != base_label
                            and ds["per_subject"][lbl].get("delta_vs_baseline_percent")
                            is not None
                            else ""
                        )
                        for lbl in labels
                    ],
                ]
                for ds in acc_m["by_dataset"]
            ],
            col_classes=["col-nowrap", "col-nowrap", *("num" for _ in labels)],
            raw_headers=True,
        )
        t2_fam = _html_table(
            [
                '<th class="col-nowrap">题型</th>',
                '<th class="num">题数</th>',
                *(_subject_th_html(lbl, extra_class="num") for lbl in labels),
            ],
            [
                [
                    escape(_fmt_task_family(fam["canonical_family"])),
                    escape(str(fam["question_count"])),
                    *[
                        escape(
                            _fmt_pct(fam["per_subject"][lbl].get("mean_score_percent"))
                        )
                        for lbl in labels
                    ],
                ]
                for fam in acc_m["by_family"]
            ],
            col_classes=["col-nowrap", "num", *("num" for _ in labels)],
            raw_headers=True,
        )

        t3 = _html_table(
            [
                "测试对象（配置组）",
                "记忆构建\nToken",
                "记忆检索\nToken",
                "答案生成\nToken",
                "自动判分\nToken",
                "LLM Token\n（实际 / 等效）",
                "Embedding\nToken",
                "整轮耗时\n（秒）",
                "写入 P50/P95\n（ms/turn）",
                "检索 P50/P95\n（ms · 本地P95）",
                "用户 E2E\nP50/P95（秒）",
                "记忆构建\n均值（秒）",
                "单题评测\nP50/P95（秒）",
            ],
            [
                [
                    escape(r["label"]),
                    escape(
                        _fmt_num(r["tokens_by_stage"]["history_build"]["total_tokens"])
                    ),
                    escape(_fmt_num(r["tokens_by_stage"]["retrieval"]["total_tokens"])),
                    escape(_fmt_num(r["tokens_by_stage"]["answer"]["total_tokens"])),
                    escape(_fmt_num(r["tokens_by_stage"]["judge"]["total_tokens"])),
                    escape(
                        f"{_fmt_num(r['all_llm_total_tokens'])} / {_fmt_num(r['all_llm_logical_tokens'])}"
                    ),
                    escape(_fmt_num(r["all_embedding_tokens"])),
                    escape(_fmt_num(r["run_wall_seconds"], digits=1)),
                    escape(
                        f"{_fmt_num(_as_dict(r.get('latency_summary')).get('add_turn_p50_ms'), digits=1)} / {_fmt_num(_as_dict(r.get('latency_summary')).get('add_turn_p95_ms'), digits=1)}"
                        + (
                            f" (异步均摊 {_fmt_num(_as_dict(r.get('latency_summary')).get('add_effective_turn_ms'), digits=1)})"
                            if _as_dict(r.get("latency_summary")).get("write_mode") == "async"
                            else ""
                        )
                    ),
                    escape(
                        f"{_fmt_num(_as_dict(r.get('latency_summary')).get('retrieval_p50_ms'), digits=1)} / {_fmt_num(_as_dict(r.get('latency_summary')).get('retrieval_p95_ms'), digits=1)} (本地 {_fmt_num(_as_dict(r.get('latency_summary')).get('retrieval_local_p95_ms'), digits=1)})"
                    ),
                    escape(
                        f"{_fmt_num(_as_dict(r.get('latency_summary')).get('user_e2e_p50_s'), digits=2)} / {_fmt_num(_as_dict(r.get('latency_summary')).get('user_e2e_p95_s'), digits=2)}"
                    ),
                    escape(
                        _fmt_num(
                            r["duration_by_stage_seconds"]["history_build"]["mean"],
                            digits=2,
                        )
                    ),
                    escape(
                        f"{_fmt_num(r['duration_by_stage_seconds']['query_total']['p50'], digits=2)} / {_fmt_num(r['duration_by_stage_seconds']['query_total']['p95'] if r['duration_by_stage_seconds']['query_total'].get('p95') is not None else r['duration_by_stage_seconds']['query_total']['p90'], digits=2)}"
                    ),
                ]
                for r in group["3_stage_cost_and_duration"]
            ],
            col_classes=["col-sticky", *("num" for _ in range(12))],
            table_class="wide-table",
        )

        t4 = _html_table(
            [
                "测试对象（配置组）",
                "LLM 命中 / 查询",
                "LLM 命中率",
                "LLM 节省 Token",
                "Embedding\n命中 / 查询（条）",
                "Embedding\n按条命中率",
                "Embedding\n整批命中率",
            ],
            [
                [
                    escape(r["label"]),
                    escape(f"{_fmt_num(r['llm_hits'])} / {_fmt_num(r['llm_lookups'])}"),
                    escape(_fmt_pct(r["llm_hit_rate_percent"])),
                    escape(_fmt_num(r["llm_saved_tokens"])),
                    escape(
                        f"{_fmt_num(r['embed_item_hits'])} / {_fmt_num(r['embed_item_lookups'])}"
                    ),
                    escape(_fmt_pct(r["embed_item_hit_rate_percent"])),
                    escape(_fmt_pct(r["embed_batch_full_hit_rate_percent"])),
                ]
                for r in group["4_cache_comparison"]
            ],
            col_classes=["col-sticky", *("num" for _ in range(6))],
            table_class="wide-table",
        )

        if diffs["questions"]:
            diff_col_count = 2 + len(labels)
            diff_thead = (
                '<th class="col-cat">类别</th>'
                '<th class="col-qinfo">题目信息</th>'
                + "".join(_subject_th_html(lbl) for lbl in labels)
            )
            diff_chips = [
                f'<button type="button" class="chip active" data-diff-cat="">全部差异题 ({len(diffs["questions"])})</button>'
            ]
            for cat_key, cat_cnt in (
                ("baseline_loss", diffs["baseline_loss_count"]),
                ("baseline_win", diffs["baseline_win_count"]),
                ("other_diff", diffs["other_diff_count"]),
            ):
                if cat_cnt:
                    diff_chips.append(
                        f'<button type="button" class="chip" data-diff-cat="{cat_key}">{escape(_diff_category_label(cat_key))} ({cat_cnt})</button>'
                    )
            diff_toolbar = (
                f'<div class="q-toolbar" data-diff-toolbar="diff-table-{g_idx}">'
                f'<div class="chip-group">{"".join(diff_chips)}</div>'
                f'<input class="filter-input" data-diff-search="diff-table-{g_idx}" type="search" placeholder="搜索题目 ID 或题干…" aria-label="搜索差异题">'
                f'<span class="toolbar-actions">'
                f'<button type="button" class="chip ghost" data-diff-bulk="expand">展开可见差异题</button>'
                f'<button type="button" class="chip ghost" data-diff-bulk="collapse">全部收起</button>'
                f"</span></div>"
                f'<p class="note">提示：点击任意差异题行，即可直接在当前行下方展开各测试对象的最终答案、根因判定与关键召回对照。</p>'
            )
            diff_tbody_parts: list[str] = []
            for q_idx, q in enumerate(diffs["questions"], start=1):
                cat = str(q["category"])
                cls = (
                    "down"
                    if cat == "baseline_loss"
                    else ("up" if cat == "baseline_win" else "flat")
                )
                row_id = f"diff-row-g{g_idx}-{q_idx}"
                cat_btn = (
                    f'<button type="button" class="diag-toggle badge {cls}" '
                    f'data-target="{row_id}" aria-expanded="false">'
                    f'{escape(_diff_category_label(cat))} <span class="caret">▾</span></button>'
                )
                q_full_text = str(
                    q.get("question") or q.get("question_preview") or "—"
                ).strip()
                search_blob = (
                    f"{q['query_id']} {q['dataset_name']} "
                    f"{_fmt_task_family(q['canonical_family'])} {q_full_text}"
                ).lower()
                q_info_cell = (
                    '<div class="q-meta-line">'
                    f"<code>{escape(str(q['query_id']))}</code>"
                    f'<span class="q-tag">{escape(str(q["dataset_name"]))}</span>'
                    f'<span class="q-tag">{escape(_fmt_task_family(q["canonical_family"]))}</span>'
                    "</div>"
                    f'<div class="q-text-preview" title="{escape(q_full_text)}">{escape(q_full_text)}</div>'
                )
                sub_cells = "".join(
                    f'<td class="col-subj-cell">{_cell_result_with_diag_html(q["per_subject"][lbl])}</td>'
                    for lbl in labels
                )
                diff_tbody_parts.append(
                    f'<tr class="diff-row" data-cat="{escape(cat)}" data-search="{escape(search_blob)}" data-target="{row_id}">'
                    f'<td class="col-cat">{cat_btn}</td>'
                    f'<td class="col-qinfo">{q_info_cell}</td>'
                    f"{sub_cells}"
                    f"</tr>"
                )
                diff_tbody_parts.append(
                    f'<tr id="{row_id}" class="diag-row" hidden>'
                    f'<td colspan="{diff_col_count}">{_render_diff_detail_body_html(q, labels, base_label)}</td>'
                    f"</tr>"
                )
            t5 = (
                f'{diff_toolbar}<div class="scroll"><table id="diff-table-{g_idx}" class="diff-table">'
                f"<thead><tr>{diff_thead}</tr></thead>"
                f"<tbody>{''.join(diff_tbody_parts)}</tbody>"
                f"</table></div>"
            )
        else:
            t5 = "<p class='note'>当前分组内各测试对象在全部题目上的结果完全一致（或仅含 1 个测试对象）。</p>"

        hist_runs = group.get("historical_runs") or []
        hist_html = ""
        if hist_runs:
            t_hist = _html_table(
                [
                    "运行目录",
                    "测试对象（配置组）",
                    "代码版本",
                    "开始时间",
                    "完成\n题数",
                    "总正确率",
                    "LLM\nToken",
                    "总耗时\n（秒）",
                    "归档原因",
                    "详细报告",
                ],
                [
                    [
                        f"<code>{escape(str(h['run_dir']))}</code>",
                        escape(
                            f"{h.get('subject_name') or h.get('subject_id')} ({h.get('config_group')})"
                            if h.get("config_group")
                            else str(h.get("subject_name") or h["label"])
                        ),
                        f"<code>{escape(str(h['commit']))}</code>"
                        if h.get("commit")
                        else "—",
                        f"<code>{escape(str(h['started_at']))}</code>"
                        if h.get("started_at")
                        else "—",
                        escape(
                            f"{h.get('succeeded_questions', 0)}/{h.get('planned_questions', 0)}"
                        ),
                        escape(_fmt_pct(h.get("overall_mean_score_percent"))),
                        escape(_fmt_num(h.get("llm_total_tokens"))),
                        escape(_fmt_num(h.get("total_wall_seconds"), digits=1)),
                        f'<span class="badge flat">{escape(str(h.get("archive_reason") or "—"))}</span>',
                        " · ".join(
                            link
                            for link in (
                                f'<a href="{escape(h["report_html"])}" target="_blank" rel="noopener noreferrer">HTML</a>'
                                if h.get("report_html")
                                else "",
                                f'<a href="{escape(h["report_md"])}" target="_blank" rel="noopener noreferrer">MD</a>'
                                if h.get("report_md")
                                else "",
                                f'<a href="{escape(h["report_json"])}" target="_blank" rel="noopener noreferrer">JSON</a>'
                                if h.get("report_json")
                                else "",
                            )
                            if link
                        )
                        or "—",
                    ]
                    for h in hist_runs
                ],
                col_classes=[
                    "col-sticky",
                    "col-nowrap",
                    "col-nowrap",
                    "col-nowrap",
                    "num",
                    "num",
                    "num",
                    "num",
                    "col-nowrap",
                    "col-nowrap",
                ],
                table_class="wide-table",
            )
            hist_html = (
                f'<details class="history-details">'
                f"<summary>当日历史 / 未完成运行记录（共 {len(hist_runs)} 次，点击展开）</summary>"
                f"{t_hist}</details>"
            )

        sections_html.append(
            f"""
<section id="g{g_idx}">
  <h2>样本集：{escape(sel_key)}</h2>
  {cards_html}
  <h3 id="g{g_idx}-s1">1. {overview_title}</h3>{t1}
  <h3 id="g{g_idx}-s2">2. 分数据集 &amp; 分题型得分矩阵</h3>
  <h4>按数据集对比</h4>{t2_ds}
  <h4>按题型对比</h4>{t2_fam}
  <h3 id="g{g_idx}-s3">3. 分阶段 Token 消耗与耗时对比</h3>{t3}
  <h3 id="g{g_idx}-s4">4. LLM 缓存与 Embedding 缓存命中率对比</h3>{t4}
  <h3 id="g{g_idx}-s5">5. 差异题聚焦</h3>
  <details id="g{g_idx}-s5-box" class="diff-collapse-box">
    <summary>展开差异题明细（共 {diffs["total_questions"]} 题：存在差异 {diffs["diff_count"]} 题 · 基线落后 {diffs["baseline_loss_count"]} 题 · 基线领先 {diffs["baseline_win_count"]} 题 · 其他差异 {diffs["other_diff_count"]} 题 · 基准：{escape(diffs["baseline_label"])}）</summary>
    <div style="margin-top:10px">
      <p class="note">共 {diffs["total_questions"]} 题：结果一致 {diffs["all_agree_count"]} 题，存在差异 {diffs["diff_count"]} 题（基线落后 {diffs["baseline_loss_count"]} 题 · 基线领先 {diffs["baseline_win_count"]} 题 · 其他差异 {diffs["other_diff_count"]} 题；基准：{escape(diffs["baseline_label"])}）</p>
      {t5}
    </div>
  </details>
  {hist_html}
</section>
"""
        )

    nav_html = ""
    if len(groups) == 1:
        nav_html = f"""  <nav>
    <a href="#g1-s1">1. {overview_title}</a>
    <a href="#g1-s2">2. 分数据集与题型矩阵</a>
    <a href="#g1-s3">3. 分阶段 Token 与耗时</a>
    <a href="#g1-s4">4. 缓存命中率对比</a>
    <a href="#g1-s5">5. 差异题聚焦</a>
  </nav>"""
    elif len(groups) > 1:
        nav_links = "".join(
            f'<a href="#g{i}">样本集：{escape(g["selection_key"])}（{g["subject_count"]} 组）</a>'
            for i, g in enumerate(groups, start=1)
        )
        nav_html = f"  <nav>{nav_links}</nav>"

    skipped_banner = ""
    if summary.get("skipped_runs"):
        skipped_items = ", ".join(
            f"<code>{escape(str(item['run_dir']))}</code>（{escape(str(item['reason']))}）"
            for item in summary["skipped_runs"]
        )
        skipped_banner = f'<div class="warn-banner">跳过 {len(summary["skipped_runs"])} 份损坏或不可读的报告：{skipped_items}</div>'

    body_content = skipped_banner + (
        "\n".join(sections_html)
        if sections_html
        else "<p class='note'>当日尚无可用的评测报告。</p>"
    )
    active_cnt = summary.get("active_subject_runs", summary["total_subject_runs"])
    archived_cnt = summary.get("archived_subject_runs", 0)
    runs_meta = (
        f"主对比 {active_cnt} 份最新有效报告（另归档同日历史/未完成 {archived_cnt} 份，共 {summary['total_subject_runs']} 份）"
        if archived_cnt
        else f"共 {summary['total_subject_runs']} 份评测报告"
    )

    topbar_html = render_topbar_html(
        breadcrumbs=[("任务管理", "/#/tasks"), (title, None)] if tasks else [
            ("报告总目录", "../"),
            ("跨天趋势看板", "../daily-trend.html"),
            (f"当日汇总 · {summary['run_date']}", None),
        ],
        badges=[
            (f"{active_cnt} 个对象", "info"),
            (f"{summary['selection_group_count']} 个样本集", "neutral"),
        ],
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · {escape(str(summary["run_date"]))}</title>
{THEME_INIT_SCRIPT}
<style>
{REPORT_THEME_CSS}
</style>
</head>
<body>
{topbar_html}
<main>
<header class="page-head">
  <div class="eyebrow">{title} · {escape(str(summary["run_date"]))}</div>
  <h1>{"任务报告对比" if tasks else "多对象评测横向对比汇总"}</h1>
  {task_links}
  <p class="meta">{escape(runs_meta)} · {summary["selection_group_count"]} 个样本集分组 · 生成时间 {escape(str(summary["generated_at"]))}</p>
{nav_html}
</header>
{body_content}
<footer>
  评测日期：{escape(str(summary["run_date"]))} · 生成时间：{escape(str(summary["generated_at"]))} · 校验码：{escape(str(summary["summary_content_sha256"])[:12])} ·
  {footer_links}
</footer>
</main>
{THEME_TOGGLE_SCRIPT}
<script>
(function(){{
  function toggleRow(row, forceOpen) {{
    var tid = row.getAttribute('data-target');
    if (!tid) return;
    var detail = document.getElementById(tid);
    if (!detail) return;
    var open = forceOpen !== undefined ? forceOpen : detail.hidden;
    detail.hidden = !open;
    row.classList.toggle('is-open', open);
    var btn = row.querySelector('.diag-toggle');
    if (btn) btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }}
  document.querySelectorAll('nav a[href$="-s5"]').forEach(function(a) {{
    a.addEventListener('click', function() {{
      var id = (a.getAttribute('href') || '').replace(/^#/, '') + '-box';
      var box = document.getElementById(id);
      if (box) box.open = true;
    }});
  }});
  document.querySelectorAll('table.diff-table').forEach(function(table) {{
    var tb = document.querySelector('[data-diff-toolbar="' + table.id + '"]');
    var state = {{cat: '', q: '', page: 1, pageSize: 25}};
    var scrollWrap = table.closest('.scroll');
    var pager = document.createElement('div');
    pager.className = 'q-pager';
    pager.innerHTML = '<span class="diff-pager-info"></span><div class="q-pager-controls"><label>每页</label><select class="filter-select diff-page-size" aria-label="每页显示条数"><option value="25" selected>25 条</option><option value="50">50 条</option><option value="100">100 条</option><option value="0">全部</option></select><button type="button" class="chip diff-prev-page">上一页</button><button type="button" class="chip diff-next-page">下一页</button></div>';
    if (scrollWrap && scrollWrap.parentNode) scrollWrap.parentNode.insertBefore(pager, scrollWrap.nextSibling);
    var pInfo = pager.querySelector('.diff-pager-info');
    var pSel = pager.querySelector('.diff-page-size');
    var pPrev = pager.querySelector('.diff-prev-page');
    var pNext = pager.querySelector('.diff-next-page');
    function apply() {{
      var matched = [];
      table.querySelectorAll('tr.diff-row').forEach(function(row) {{
        var show = true;
        if (state.cat && row.getAttribute('data-cat') !== state.cat) show = false;
        if (state.q && (row.getAttribute('data-search') || '').indexOf(state.q) === -1) show = false;
        if (show) {{
          matched.push(row);
        }} else {{
          row.hidden = true;
          toggleRow(row, false);
        }}
      }});
      var total = matched.length;
      var ps = state.pageSize;
      var pages = ps > 0 ? Math.max(1, Math.ceil(total / ps)) : 1;
      if (state.page > pages) state.page = pages;
      if (state.page < 1) state.page = 1;
      var start = ps > 0 ? (state.page - 1) * ps : 0;
      var end = ps > 0 ? start + ps : total;
      matched.forEach(function(row, idx) {{
        var inPage = idx >= start && idx < end;
        row.hidden = !inPage;
        if (!inPage) toggleRow(row, false);
      }});
      var emptyRow = table.querySelector('tr.empty-filter-row');
      if (!emptyRow && table.tBodies[0]) {{
        emptyRow = document.createElement('tr');
        emptyRow.className = 'empty-filter-row';
        var colCount = table.querySelectorAll('thead th').length || 6;
        emptyRow.innerHTML = '<td colspan="' + colCount + '">没有匹配的差异题目，请调整筛选条件。</td>';
        table.tBodies[0].appendChild(emptyRow);
      }}
      if (emptyRow) emptyRow.hidden = total > 0;
      var totalAll = table.querySelectorAll('tr.diff-row').length;
      pager.style.display = totalAll <= 25 && total <= 25 ? 'none' : 'flex';
      if (pInfo) {{
        var lo = total ? start + 1 : 0;
        var hi = Math.min(total, end);
        pInfo.textContent = '显示第 ' + lo + '–' + hi + ' 条 / 共 ' + total + ' 条匹配（第 ' + state.page + ' / ' + pages + ' 页）';
      }}
      if (pPrev) pPrev.disabled = state.page <= 1;
      if (pNext) pNext.disabled = state.page >= pages;
    }}
    if (pSel) pSel.addEventListener('change', function() {{ state.pageSize = parseInt(pSel.value, 10) || 0; state.page = 1; apply(); }});
    if (pPrev) pPrev.addEventListener('click', function() {{ if (state.page > 1) {{ state.page -= 1; apply(); }} }});
    if (pNext) pNext.addEventListener('click', function() {{ state.page += 1; apply(); }});
    table.addEventListener('click', function(e) {{
      if (e.target.closest('tr.diag-row')) return;
      var row = e.target.closest('tr.diff-row');
      if (row) toggleRow(row);
    }});
    if (tb) {{
      tb.addEventListener('click', function(e) {{
        var chip = e.target.closest('button.chip');
        if (!chip) return;
        var bulk = chip.getAttribute('data-diff-bulk');
        if (bulk) {{
          var open = bulk === 'expand';
          table.querySelectorAll('tr.diff-row').forEach(function(r) {{
            if (!r.hidden) toggleRow(r, open);
          }});
          return;
        }}
        if (chip.hasAttribute('data-diff-cat')) {{
          state.cat = chip.getAttribute('data-diff-cat') || '';
          state.page = 1;
          tb.querySelectorAll('.chip-group .chip').forEach(function(c) {{
            c.classList.toggle('active', c === chip);
          }});
          apply();
        }}
      }});
      var inp = tb.querySelector('[data-diff-search]');
      if (inp) inp.addEventListener('input', function() {{
        state.q = inp.value.trim().toLowerCase();
        state.page = 1;
        apply();
      }});
    }}
    apply();
  }});
}})();
</script>
</body></html>
"""


def write_daily_summary(
    summary: Mapping[str, Any], date_dir: str | Path
) -> dict[str, str]:
    root = Path(date_dir).resolve()
    json_path = root / SUMMARY_FILENAMES[0]
    md_path = root / SUMMARY_FILENAMES[1]
    html_path = root / SUMMARY_FILENAMES[2]
    _atomic_write_text(
        json_path,
        json.dumps(sanitize_json_value(summary), ensure_ascii=False, indent=2, allow_nan=False) + "\n",
    )
    _atomic_write_text(md_path, render_daily_summary_markdown(summary))
    _atomic_write_text(html_path, render_daily_summary_html(summary))
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
        "html_path": str(html_path.resolve()),
    }


def generate_daily_summary(
    date_dir: str | Path,
    *,
    run_date: str | None = None,
    generated_at: str | None = None,
    include_all_runs: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Collect all subject reports in `date_dir`, build summary, and atomically write JSON/MD/HTML."""
    root = Path(date_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Date directory does not exist: {root}")
    summary = build_daily_summary(
        root,
        run_date=run_date,
        generated_at=generated_at,
        include_all_runs=include_all_runs,
    )
    paths = write_daily_summary(summary, root)
    return summary, paths


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate daily multi-subject comparison summary (JSON/MD/HTML)."
    )
    parser.add_argument(
        "date_dir",
        type=Path,
        help="Date directory containing per-subject daily_eval_report.json folders.",
    )
    parser.add_argument("--run-date", default=None, help="Override run date label")
    parser.add_argument(
        "--include-all-runs",
        action="store_true",
        help="Include all same-day historical/incomplete runs in main tables instead of folding them",
    )
    args = parser.parse_args(argv)
    if not args.date_dir.is_dir():
        print(
            f"Error: date directory does not exist: {args.date_dir.resolve()}",
            file=sys.stderr,
        )
        return 2
    summary, paths = generate_daily_summary(
        args.date_dir,
        run_date=args.run_date,
        include_all_runs=args.include_all_runs,
    )
    print(
        json.dumps(
            {
                "run_date": summary["run_date"],
                "total_subject_runs": summary["total_subject_runs"],
                "active_subject_runs": summary["active_subject_runs"],
                "archived_subject_runs": summary["archived_subject_runs"],
                "selection_group_count": summary["selection_group_count"],
                "paths": paths,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
