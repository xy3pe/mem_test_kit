"""Execution planning, append-only output dirs, frozen validation, and daily-suite-index."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, atomic_write_text
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.suite_config import SuiteConfig, TargetConfig
from mem_eval_workbench.reporting.daily_report import REPORT_FILENAMES

_RUN_TAG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


def _md_escape(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def validate_run_tag(run_tag: str) -> str:
    """Validate optional append-only run tag suffix."""
    cleaned = run_tag.strip()
    if cleaned and not _RUN_TAG_RE.match(cleaned):
        raise ValueError(f"Invalid run_tag {run_tag!r}; expected [a-zA-Z0-9][a-zA-Z0-9._-]*")
    return cleaned


def target_out_dir(date_dir: Path, target: TargetConfig, run_tag: str = "") -> Path:
    """Compute base output directory path for one target under ``date_dir``."""
    tag = validate_run_tag(run_tag)
    suffix = f"__{tag}" if tag else ""
    return date_dir / f"{target.run_dir_name}{suffix}"


def allocate_append_only_out_dir(
    date_dir: Path,
    target: TargetConfig,
    *,
    run_tag: str = "",
    retry_failed: bool = False,
) -> Path:
    """Return an immutable output dir: reuse only when retrying; otherwise auto-suffix."""
    base = target_out_dir(date_dir, target, run_tag=run_tag)
    if retry_failed:
        return base
    if not base.exists() or (base.is_dir() and not any(base.iterdir())):
        return base
    stamp = datetime.now(SHANGHAI_TZ).strftime("%H%M%S")
    candidate = date_dir / f"{base.name}__{stamp}"
    seq = 2
    while candidate.exists() and (not candidate.is_dir() or any(candidate.iterdir())):
        candidate = date_dir / f"{base.name}__{stamp}_{seq}"
        seq += 1
    return candidate


def validate_frozen_dir(
    frozen_dir: Path,
    *,
    expected_config_sha: str,
    expected_granularity: str,
) -> None:
    """Fail-closed validation that a reused frozen directory matches the sampling contract."""
    manifest_path = frozen_dir / "mini8-selection-manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError(
            f"Incomplete frozen selection at {frozen_dir}: missing mini8-selection-manifest.json"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"Unreadable frozen selection manifest at {manifest_path}: {exc}"
        ) from exc
    if not isinstance(manifest, dict):
        raise RuntimeError(
            f"Invalid frozen selection manifest at {manifest_path}: expected JSON object"
        )
    actual_sha = str(manifest.get("config_sha256", ""))
    if actual_sha != expected_config_sha:
        raise RuntimeError(
            f"Frozen selection sampling mismatch at {frozen_dir}: "
            f"expected config_sha256={expected_config_sha[:12]}, "
            f"found {actual_sha[:12] or 'missing'}"
        )
    actual_gran = str(manifest.get("longmemeval_granularity", ""))
    if actual_gran and actual_gran != expected_granularity:
        raise RuntimeError(
            f"Frozen selection granularity mismatch at {frozen_dir}: "
            f"expected {expected_granularity!r}, found {actual_gran!r}"
        )
    sources = manifest.get("sources")
    if not isinstance(sources, dict) or not sources:
        raise RuntimeError(f"Invalid frozen selection manifest at {manifest_path}: missing sources")
    expected_queries = sum(int(entry["query_count"]) for entry in sources.values())
    expected_histories = sum(int(entry["history_count"]) for entry in sources.values())
    queries_dir = frozen_dir / "artifacts/canonical/queries"
    histories_dir = frozen_dir / "artifacts/canonical/histories"
    if not queries_dir.is_dir() or not histories_dir.is_dir():
        raise RuntimeError(
            f"Incomplete frozen selection at {frozen_dir}: missing canonical artifacts directories"
        )
    actual_queries = len(list(queries_dir.glob("*.json")))
    actual_histories = len(list(histories_dir.glob("*.json")))
    if expected_queries <= 0 or actual_queries != expected_queries:
        raise RuntimeError(
            f"Incomplete frozen selection at {frozen_dir}: "
            f"expected {expected_queries} query artifacts, found {actual_queries}"
        )
    if expected_histories <= 0 or actual_histories != expected_histories:
        raise RuntimeError(
            f"Incomplete frozen selection at {frozen_dir}: "
            f"expected {expected_histories} history artifacts, found {actual_histories}"
        )


def build_execution_plan(
    suite: SuiteConfig,
    *,
    run_date: str,
    reports_root: Path,
    run_tag: str = "",
    **filters: Any,
) -> dict[str, Any]:
    """Build a dry-run execution plan listing matched targets and expected outputs."""
    targets = suite.select_targets(
        target_ids=tuple(filters.get("target_ids") or ()),
        subjects=tuple(filters.get("subjects") or ()),
        config_groups=tuple(filters.get("config_groups") or ()),
        include_disabled=bool(filters.get("include_disabled", False)),
    )
    date_dir = reports_root / run_date
    entries = []
    for target in targets:
        out_dir = target_out_dir(date_dir, target, run_tag=run_tag)
        exists_non_empty = out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir()))
        entries.append(
            {
                "target_id": target.id,
                "subject_id": target.subject_id,
                "subject_name": target.subject_name,
                "subject_type": target.subject_type,
                "config_group": target.config_group,
                "description": target.description,
                "cutoffs": list(target.cutoffs),
                "primary_cutoff": target.primary_cutoff,
                "sampling_config": str(target.sampling_config),
                "llm_model": target.llm.model,
                "embedding_model": target.embedding.model,
                "llm_cache_mode": target.cache.llm_cache_mode,
                "embedding_cache_mode": target.cache.embedding_cache_mode,
                "output_dir": str(out_dir),
                "output_dir_exists": exists_non_empty,
                "will_auto_suffix": exists_non_empty,
                "report_files": [str(out_dir / name) for name in REPORT_FILENAMES],
            }
        )
    return {
        "run_date": run_date,
        "suite_config": str(suite.config_path),
        "date_dir": str(date_dir),
        "target_count": len(entries),
        "targets": entries,
    }


def summarize_report_for_index(
    out_dir: Path,
    *,
    date_dir: Path,
    target_id: str,
    status: str,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize one target output directory for ``daily-suite-index.json``."""
    info = meta or {}
    out_dir = out_dir.resolve()
    date_dir = date_dir.resolve()
    json_path = out_dir / REPORT_FILENAMES[0]
    elapsed_seconds = info.get("elapsed_seconds")
    finished_at = info.get("finished_at")
    entry: dict[str, Any] = {
        "target_id": target_id,
        "output_dir": os.path.relpath(out_dir, date_dir),
        "status": status,
        "exit_code": int(info.get("exit_code", 0)),
        "elapsed_seconds": (
            round(float(elapsed_seconds), 2) if elapsed_seconds is not None else None
        ),
        "finished_at": (
            str(finished_at)
            if finished_at is not None
            else datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
        ),
        "error": info.get("error"),
        "report_json": os.path.relpath(json_path, date_dir) if json_path.is_file() else None,
        "report_md": (
            os.path.relpath(out_dir / REPORT_FILENAMES[1], date_dir)
            if (out_dir / REPORT_FILENAMES[1]).is_file()
            else None
        ),
        "report_html": (
            os.path.relpath(out_dir / REPORT_FILENAMES[2], date_dir)
            if (out_dir / REPORT_FILENAMES[2]).is_file()
            else None
        ),
    }
    if json_path.is_file():
        try:
            report = json.loads(json_path.read_text(encoding="utf-8"))
            acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
            tot = report["4_question_token_usage_by_stage"]["totals_by_stage"]
            cache = report["6_cache_hit_rate_stats"]
            entry.update(
                {
                    "subject_id": report["1_test_subject"]["subject_id"],
                    "subject_name": report["1_test_subject"]["subject_name"],
                    "subject_type": report["1_test_subject"]["subject_type"],
                    "config_group": report["2_config_group"]["config_group"],
                    "primary_cutoff": report["2_config_group"]["primary_cutoff"],
                    "succeeded_questions": acc["succeeded_questions"],
                    "planned_questions": acc["planned_questions"],
                    "overall_mean_score_percent": acc["overall_mean_score_percent"],
                    "binary_accuracy_percent": acc["binary_accuracy_percent"],
                    "llm_total_tokens": tot["all_llm"]["total_tokens"],
                    "embedding_total_tokens": tot["all_embedding"]["total_tokens"],
                    "llm_cache_hit_rate_percent": cache["llm_cache"]["hit_rate_percent"],
                    "embedding_cache_hit_rate_percent": cache["embedding_cache"][
                        "item_hit_rate_percent"
                    ],
                }
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return entry


def _load_existing_index_entries(date_dir: Path) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    existing_index = date_dir / "daily-suite-index.json"
    if not existing_index.is_file():
        return merged
    try:
        doc = json.loads(existing_index.read_text(encoding="utf-8"))
    except (ValueError, OSError, TypeError):
        return merged
    if not isinstance(doc, dict):
        return merged
    for prev in doc.get("reports") or ():
        if not isinstance(prev, dict):
            continue
        out_rel = str(prev.get("output_dir") or "").strip()
        out_path = (date_dir / out_rel).resolve() if out_rel else None
        if not out_rel or out_path is None or not out_path.is_dir():
            continue
        merged[out_rel] = summarize_report_for_index(
            out_path,
            date_dir=date_dir,
            target_id=str(prev.get("target_id") or out_rel),
            status=str(prev.get("status") or "unknown"),
            meta={
                "exit_code": int(prev.get("exit_code", 0) or 0),
                "elapsed_seconds": prev.get("elapsed_seconds"),
                "error": prev.get("error"),
                "finished_at": prev.get("finished_at") or "",
            },
        )
    return merged


def _scan_unindexed_report_dirs(date_dir: Path, merged: dict[str, dict[str, Any]]) -> None:
    if not date_dir.is_dir():
        return
    for child in sorted(date_dir.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        out_rel = os.path.relpath(child, date_dir)
        if out_rel in merged or not (child / REPORT_FILENAMES[0]).is_file():
            continue
        try:
            rep = json.loads((child / REPORT_FILENAMES[0]).read_text(encoding="utf-8"))
            acc = rep["3_question_results_and_accuracy"]["overall_accuracy"]
            ok = (
                acc["succeeded_questions"] == acc["planned_questions"]
                and acc["planned_questions"] > 0
            )
            merged[out_rel] = summarize_report_for_index(
                child,
                date_dir=date_dir,
                target_id=out_rel,
                status="succeeded" if ok else "completed_with_errors",
                meta={"exit_code": 0 if ok else 1},
            )
        except (ValueError, KeyError, OSError, TypeError):
            continue


def merge_date_index_entries(
    date_dir: Path,
    current_entries: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge current invocation entries with existing index and sibling report directories."""
    resolved = date_dir.resolve()
    merged = _load_existing_index_entries(resolved)
    _scan_unindexed_report_dirs(resolved, merged)
    for entry in current_entries:
        out_rel = str(entry.get("output_dir") or entry.get("target_id") or "")
        if out_rel:
            merged[out_rel] = dict(entry)
    return [merged[key] for key in sorted(merged)]


def write_daily_index(
    date_dir: Path, *, run_date: str, entries: Sequence[dict[str, Any]]
) -> dict[str, str]:
    """Write ``daily-suite-index.json`` and ``daily-suite-index.md`` atomically."""
    payload = {
        "schema_version": 1,
        "run_date": run_date,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "target_count": len(entries),
        "succeeded_targets": sum(1 for entry in entries if entry["status"] == "succeeded"),
        "failed_targets": sum(1 for entry in entries if entry["status"] != "succeeded"),
        "reports": list(entries),
    }
    json_path = date_dir / "daily-suite-index.json"
    md_path = date_dir / "daily-suite-index.md"
    atomic_write_json(json_path, payload, mode=0o644)

    def _fmt(val: Any, suffix: str = "") -> str:
        if val is None:
            return "—"
        if isinstance(val, float):
            return f"{val:.2f}{suffix}"
        if isinstance(val, int):
            return f"{val:,}{suffix}"
        return f"{val}{suffix}"

    status_labels = {"succeeded": "成功", "failed": "失败", "completed_with_errors": "部分异常"}
    summary_files = (
        ("daily-summary.html", "汇总对比报告 (HTML)"),
        ("daily-summary.md", "汇总对比报告 (Markdown)"),
        ("daily-summary.json", "汇总数据 (JSON)"),
    )
    summary_links = [
        f"[{label}]({fname})" for fname, label in summary_files if (date_dir / fname).is_file()
    ]
    lines = [
        f"# 每日评测报告目录 — {run_date}",
        "",
        f"> 评测日期：{run_date} | 生成时间：{payload['generated_at']} | "
        f"共 {payload['target_count']} 个配置组（成功 {payload['succeeded_targets']} / "
        f"异常 {payload['failed_targets']}）",
        "",
    ]
    if summary_links:
        lines.extend(["**当日汇总报告**：" + " · ".join(summary_links), ""])
    lines.extend(
        [
            "| 测试对象 | 配置组 | 状态 | 完成题数 | 总正确率 | LLM Token | "
            "Embedding Token | LLM 缓存命中率 | Embedding 缓存命中率 | 详细报告 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for entry in entries:
        links = [
            f"[{lbl}]({entry[key]})"
            for key, lbl in (("report_html", "HTML"), ("report_md", "MD"), ("report_json", "JSON"))
            if entry.get(key)
        ]
        done = (
            f"{entry.get('succeeded_questions', 0)}/{entry.get('planned_questions', 0)}"
            if "planned_questions" in entry
            else "—"
        )
        raw_status = str(entry["status"])
        cells = (
            str(entry.get("subject_name") or entry["target_id"]),
            str(entry.get("config_group") or "—"),
            status_labels.get(raw_status, raw_status),
            done,
            _fmt(entry.get("overall_mean_score_percent"), "%"),
            _fmt(entry.get("llm_total_tokens")),
            _fmt(entry.get("embedding_total_tokens")),
            _fmt(entry.get("llm_cache_hit_rate_percent"), "%"),
            _fmt(entry.get("embedding_cache_hit_rate_percent"), "%"),
            " · ".join(links) if links else "—",
        )
        lines.append("| " + " | ".join(_md_escape(cell) for cell in cells) + " |")
    lines.append("")
    atomic_write_text(md_path, "\n".join(lines), mode=0o644)
    return {"json_path": str(json_path.resolve()), "markdown_path": str(md_path.resolve())}


__all__ = [
    "allocate_append_only_out_dir",
    "build_execution_plan",
    "merge_date_index_entries",
    "summarize_report_for_index",
    "target_out_dir",
    "validate_frozen_dir",
    "validate_run_tag",
    "write_daily_index",
]
