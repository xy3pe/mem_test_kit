"""Daily multi-subject evaluation orchestrator and report indexer."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

import yaml

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backend_container import check_ephemeral_docker_ready, ephemeral_backend
from daily_diff import (
    build_regression_webhook_payload,
    diff_runs,
    write_daily_diff,
)
from daily_prune import prune_reports_root
from daily_report import REPORT_FILENAMES, generate_report_for_run
from daily_summary import generate_daily_summary
from daily_trend_html import render_daily_trend_html
from daily_update import update_repositories
from suite_config import DailySuiteConfig, TargetConfig, load_suite_config

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SUITE = HERE / "daily_suite.yml"
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")
_RUN_TAG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_CLOCK_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def resolve_deadline_at_epoch(
    deadline_at: str,
    *,
    now_epoch: float,
    tz: ZoneInfo = SHANGHAI_TZ,
) -> float:
    """Resolve the next occurrence of a daily wall-clock HH:MM cutoff in `tz`."""
    raw = str(deadline_at or "").strip()
    match = _CLOCK_HHMM_RE.fullmatch(raw)
    if not match:
        raise ValueError(
            f"Invalid DAILY_DEADLINE_AT / --deadline-at value {deadline_at!r}; expected HH:MM (00:00..23:59)"
        )
    hour, minute = int(match.group(1)), int(match.group(2))
    now_dt = datetime.fromtimestamp(now_epoch, tz=tz)
    target_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target_dt <= now_dt:
        target_dt = target_dt + timedelta(days=1)
    return target_dt.timestamp()


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strict_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _env_nonneg_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        return default
    if not math.isfinite(parsed) or parsed < 0:
        return default
    return parsed


def _md_escape(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _validate_run_tag(run_tag: str) -> str:
    cleaned = run_tag.strip()
    if cleaned and not _RUN_TAG_RE.match(cleaned):
        raise ValueError(
            f"Invalid run_tag {run_tag!r}; expected [a-zA-Z0-9][a-zA-Z0-9._-]*"
        )
    return cleaned


def _atomic_write(path: Path, text: str) -> None:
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


def _today_shanghai() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")


def _now_shanghai_stamp() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d_%H-%M-%S")


def _default_reports_root() -> Path:
    explicit = os.getenv("MINI8_REPORTS_ROOT", "").strip()
    if explicit:
        return Path(explicit).resolve()
    bench_root = Path(
        os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")
    )
    return (bench_root / "reports").resolve()


def _target_out_dir(date_dir: Path, target: TargetConfig, run_tag: str = "") -> Path:
    tag = _validate_run_tag(run_tag)
    suffix = f"__{tag}" if tag else ""
    return date_dir / f"{target.run_dir_name}{suffix}"


def _allocate_append_only_out_dir(
    date_dir: Path,
    target: TargetConfig,
    *,
    run_tag: str = "",
    retry_failed: bool = False,
) -> Path:
    """Return an immutable output dir: reuse only when retrying; otherwise auto-suffix on collision."""
    base = _target_out_dir(date_dir, target, run_tag=run_tag)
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


def build_execution_plan(
    suite: DailySuiteConfig,
    *,
    run_date: str,
    reports_root: Path,
    target_ids: tuple[str, ...] = (),
    subjects: tuple[str, ...] = (),
    config_groups: tuple[str, ...] = (),
    include_disabled: bool = False,
    run_tag: str = "",
) -> dict[str, Any]:
    targets = suite.select_targets(
        target_ids=target_ids,
        subjects=subjects,
        config_groups=config_groups,
        include_disabled=include_disabled,
    )
    date_dir = reports_root / run_date
    entries = []
    for target in targets:
        out_dir = _target_out_dir(date_dir, target, run_tag=run_tag)
        exists_non_empty = out_dir.exists() and (
            not out_dir.is_dir() or any(out_dir.iterdir())
        )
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


def _summarize_report_for_index(
    out_dir: Path,
    *,
    date_dir: Path,
    target_id: str,
    status: str,
    exit_code: int,
    elapsed_seconds: float | None = None,
    error: str | None = None,
    finished_at: str | None = None,
) -> dict[str, Any]:
    out_dir = out_dir.resolve()
    date_dir = date_dir.resolve()
    json_path = out_dir / REPORT_FILENAMES[0]
    entry: dict[str, Any] = {
        "target_id": target_id,
        "output_dir": os.path.relpath(out_dir, date_dir),
        "status": status,
        "exit_code": exit_code,
        "elapsed_seconds": round(elapsed_seconds, 2)
        if elapsed_seconds is not None
        else None,
        "finished_at": finished_at
        if finished_at is not None
        else datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "error": error,
        "report_json": os.path.relpath(json_path, date_dir)
        if json_path.is_file()
        else None,
        "report_md": os.path.relpath(out_dir / REPORT_FILENAMES[1], date_dir)
        if (out_dir / REPORT_FILENAMES[1]).is_file()
        else None,
        "report_html": os.path.relpath(out_dir / REPORT_FILENAMES[2], date_dir)
        if (out_dir / REPORT_FILENAMES[2]).is_file()
        else None,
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
                    "llm_cache_hit_rate_percent": cache["llm_cache"][
                        "hit_rate_percent"
                    ],
                    "embedding_cache_hit_rate_percent": cache["embedding_cache"][
                        "item_hit_rate_percent"
                    ],
                }
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return entry


def _merge_date_index_entries(
    date_dir: Path,
    current_entries: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge current invocation entries with existing date-dir index & report directories."""
    date_dir = date_dir.resolve()
    merged: dict[str, dict[str, Any]] = {}
    existing_index = date_dir / "daily-suite-index.json"
    if existing_index.is_file():
        try:
            doc = json.loads(existing_index.read_text(encoding="utf-8"))
        except (ValueError, OSError, TypeError):
            doc = None
        if isinstance(doc, dict):
            for prev in doc.get("reports") or ():
                if not isinstance(prev, dict):
                    continue
                try:
                    out_rel = str(prev.get("output_dir") or "").strip()
                    if not out_rel:
                        continue
                    out_path = (date_dir / out_rel).resolve()
                    if not out_path.is_dir():
                        continue
                    refreshed = _summarize_report_for_index(
                        out_path,
                        date_dir=date_dir,
                        target_id=str(prev.get("target_id") or out_rel),
                        status=str(prev.get("status") or "unknown"),
                        exit_code=int(prev.get("exit_code", 0) or 0),
                        elapsed_seconds=prev.get("elapsed_seconds"),
                        error=prev.get("error"),
                        finished_at=prev.get("finished_at") or "",
                    )
                    merged[out_rel] = refreshed
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue

    if date_dir.is_dir():
        for child in sorted(date_dir.iterdir()):
            if (
                not child.is_dir()
                or child.name.startswith(".")
                or child.name.startswith("_")
            ):
                continue
            out_rel = os.path.relpath(child, date_dir)
            if out_rel in merged or not (child / REPORT_FILENAMES[0]).is_file():
                continue
            try:
                rep = json.loads(
                    (child / REPORT_FILENAMES[0]).read_text(encoding="utf-8")
                )
                acc = rep["3_question_results_and_accuracy"]["overall_accuracy"]
                ok = (
                    acc["succeeded_questions"] == acc["planned_questions"]
                    and acc["planned_questions"] > 0
                )
                merged[out_rel] = _summarize_report_for_index(
                    child,
                    date_dir=date_dir,
                    target_id=out_rel,
                    status="succeeded" if ok else "completed_with_errors",
                    exit_code=0 if ok else 1,
                )
            except (ValueError, KeyError, OSError, TypeError):
                continue

    for entry in current_entries:
        out_rel = str(entry.get("output_dir") or entry.get("target_id") or "")
        if out_rel:
            merged[out_rel] = dict(entry)

    return [merged[key] for key in sorted(merged)]


def write_daily_index(
    date_dir: Path, *, run_date: str, entries: Sequence[dict[str, Any]]
) -> dict[str, str]:
    payload = {
        "schema_version": 1,
        "run_date": run_date,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "target_count": len(entries),
        "succeeded_targets": sum(1 for e in entries if e["status"] == "succeeded"),
        "failed_targets": sum(1 for e in entries if e["status"] != "succeeded"),
        "reports": list(entries),
    }
    json_path = date_dir / "daily-suite-index.json"
    md_path = date_dir / "daily-suite-index.md"
    _atomic_write(json_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def _fmt(v: Any, suffix: str = "") -> str:
        if v is None:
            return "—"
        if isinstance(v, float):
            return f"{v:.2f}{suffix}"
        if isinstance(v, int):
            return f"{v:,}{suffix}"
        return f"{v}{suffix}"

    status_labels = {
        "succeeded": "成功",
        "failed": "失败",
        "completed_with_errors": "部分异常",
    }
    summary_links = [
        link
        for fname, label in (
            ("daily-summary.html", "汇总对比报告 (HTML)"),
            ("daily-summary.md", "汇总对比报告 (Markdown)"),
            ("daily-summary.json", "汇总数据 (JSON)"),
        )
        for link in ([f"[{label}]({fname})"] if (date_dir / fname).is_file() else [])
    ]
    lines = [
        f"# 每日评测报告目录 — {run_date}",
        "",
        f"> 评测日期：{run_date} | 生成时间：{payload['generated_at']} | 共 {payload['target_count']} 个配置组（成功 {payload['succeeded_targets']} / 异常 {payload['failed_targets']}）",
        "",
    ]
    if summary_links:
        lines.extend(["**当日汇总报告**：" + " · ".join(summary_links), ""])
    lines.extend(
        [
            "| 测试对象 | 配置组 | 状态 | 完成题数 | 总正确率 | LLM Token | Embedding Token | LLM 缓存命中率 | Embedding 缓存命中率 | 详细报告 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for e in entries:
        links = []
        if e.get("report_html"):
            links.append(f"[HTML]({e['report_html']})")
        if e.get("report_md"):
            links.append(f"[MD]({e['report_md']})")
        if e.get("report_json"):
            links.append(f"[JSON]({e['report_json']})")
        done = (
            f"{e.get('succeeded_questions', 0)}/{e.get('planned_questions', 0)}"
            if "planned_questions" in e
            else "—"
        )
        raw_status = str(e["status"])
        lines.append(
            "| "
            + " | ".join(
                _md_escape(cell)
                for cell in (
                    str(e.get("subject_name") or e["target_id"]),
                    str(e.get("config_group") or "—"),
                    status_labels.get(raw_status, raw_status),
                    done,
                    _fmt(e.get("overall_mean_score_percent"), "%"),
                    _fmt(e.get("llm_total_tokens")),
                    _fmt(e.get("embedding_total_tokens")),
                    _fmt(e.get("llm_cache_hit_rate_percent"), "%"),
                    _fmt(e.get("embedding_cache_hit_rate_percent"), "%"),
                    " · ".join(links) if links else "—",
                )
            )
            + " |"
        )
    lines.append("")
    _atomic_write(md_path, "\n".join(lines))
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
    }


def _notify_webhook(
    url: str, *, payload: dict[str, Any], timeout_seconds: float = 10.0
) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {
            "sent": False,
            "error": f"ValueError: unsupported webhook URL scheme {parsed.scheme!r}",
        }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        opener = (
            urllib.request.build_opener()
            if _should_trust_env(url)
            else urllib.request.build_opener(urllib.request.ProxyHandler({}))
        )
        with opener.open(req, timeout=timeout_seconds) as resp:
            return {"sent": True, "status_code": int(resp.status)}
    except Exception as exc:
        return {"sent": False, "error": f"{type(exc).__name__}: {exc}"}


def _is_report_official_main(subject_section: Mapping[str, Any]) -> bool:
    """Delegate to template/evaluation/control/sut_source.is_report_official_main without heavy package imports."""
    import importlib.util

    sut_src_path = HERE.parent / "template" / "evaluation" / "control" / "sut_source.py"
    mod = sys.modules.get("_mem2_sut_source_standalone")
    if mod is None and sut_src_path.is_file():
        spec = importlib.util.spec_from_file_location("_mem2_sut_source_standalone", sut_src_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            sys.modules["_mem2_sut_source_standalone"] = mod
    if mod is not None and hasattr(mod, "is_report_official_main"):
        return bool(mod.is_report_official_main(subject_section))
    return not bool(subject_section.get("is_custom_branch"))


def _batch_suite_meta(date_dir: Path) -> dict[str, Any]:
    suite_path = date_dir / ".console-suite" / "suite.json"
    if not suite_path.is_file():
        return {}
    try:
        doc = json.loads(suite_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def build_daily_trend(reports_root: Path) -> dict[str, Any]:
    """Aggregate all preserved daily subject reports across dates into a trend table."""
    root = Path(reports_root).resolve()
    rows: list[dict[str, Any]] = []
    if root.is_dir():
        for date_dir in sorted(root.iterdir()):
            if not date_dir.is_dir() or not _DATE_DIR_RE.match(date_dir.name):
                continue
            suite_meta = _batch_suite_meta(date_dir)
            suite_trigger_source = str(suite_meta.get("trigger_source") or "").strip()
            suite_is_profile_suite = suite_trigger_source == "profile_suite"
            suite_marked_non_official = suite_is_profile_suite or (
                suite_meta.get("is_official_main") is False
            )
            batch_rows: list[dict[str, Any]] = []
            for run_dir in sorted(date_dir.iterdir()):
                if (
                    not run_dir.is_dir()
                    or run_dir.name.startswith(".")
                    or run_dir.name.startswith("_")
                ):
                    continue
                json_path = run_dir / REPORT_FILENAMES[0]
                if not json_path.is_file():
                    continue
                try:
                    report = json.loads(json_path.read_text(encoding="utf-8"))
                    if not isinstance(report, dict):
                        continue
                    s1 = report["1_test_subject"]
                    s2 = report["2_config_group"]
                    s3 = report["3_question_results_and_accuracy"]
                    acc = s3["overall_accuracy"]
                    tot = report["4_question_token_usage_by_stage"]["totals_by_stage"]
                    cache = report["6_cache_hit_rate_stats"]
                    if not all(
                        isinstance(section, dict)
                        for section in (s1, s2, s3, acc, tot, cache)
                    ):
                        continue
                    diag_sum = (
                        s3.get("failure_diagnosis_summary")
                        if isinstance(s3.get("failure_diagnosis_summary"), dict)
                        else {}
                    )
                    failure_diagnosis_counts: dict[str, int] = {}
                    for cat_item in diag_sum.get("by_category") or ():
                        if isinstance(cat_item, dict) and cat_item.get("code"):
                            failure_diagnosis_counts[str(cat_item["code"])] = int(
                                cat_item.get("count") or 0
                            )
                    selection = s1.get("selection")
                    raw_sel_key = (
                        selection.get("selection_key")
                        if isinstance(selection, dict)
                        else None
                    )
                    selection_key = (
                        str(raw_sel_key).strip()
                        if raw_sel_key not in (None, "")
                        else ""
                    )
                    planned = acc.get("planned_questions")
                    succeeded = acc.get("succeeded_questions")
                    is_complete = (
                        _is_strict_int(planned)
                        and _is_strict_int(succeeded)
                        and planned > 0
                        and succeeded == planned
                    )
                    sort_ts = str(
                        s1.get("started_at")
                        or report.get("generated_at")
                        or datetime.fromtimestamp(
                            json_path.stat().st_mtime, tz=SHANGHAI_TZ
                        ).isoformat(timespec="seconds")
                    )
                    all_llm = (
                        tot.get("all_llm")
                        if isinstance(tot.get("all_llm"), dict)
                        else {}
                    )
                    all_embed = (
                        tot.get("all_embedding")
                        if isinstance(tot.get("all_embedding"), dict)
                        else {}
                    )
                    llm_cache = (
                        cache.get("llm_cache")
                        if isinstance(cache.get("llm_cache"), dict)
                        else {}
                    )
                    embed_cache = (
                        cache.get("embedding_cache")
                        if isinstance(cache.get("embedding_cache"), dict)
                        else {}
                    )
                    s5 = (
                        report.get("5_question_duration_by_stage")
                        if isinstance(report.get("5_question_duration_by_stage"), dict)
                        else {}
                    )
                    lp = (
                        s5.get("latency_profile")
                        if isinstance(s5.get("latency_profile"), dict)
                        else {}
                    )
                    lw = lp.get("write") if isinstance(lp.get("write"), dict) else {}
                    lr = lp.get("retrieval") if isinstance(lp.get("retrieval"), dict) else {}
                    le = lp.get("user_e2e") if isinstance(lp.get("user_e2e"), dict) else {}
                    lw_ack = lw.get("add_ack_ms") if isinstance(lw.get("add_ack_ms"), dict) else {}
                    lr_net = lr.get("net_ms") if isinstance(lr.get("net_ms"), dict) else {}
                    lr_loc = lr.get("local_engine_ms") if isinstance(lr.get("local_engine_ms"), dict) else {}
                    le_net = le.get("net_seconds") if isinstance(le.get("net_seconds"), dict) else {}
                    md_path = run_dir / REPORT_FILENAMES[1]
                    html_path = run_dir / REPORT_FILENAMES[2]
                    repo_url = str(s1.get("sut_repo") or s1.get("repository") or "").strip()
                    sut_ref = str(s1.get("ref") or s1.get("sut_branch") or "").strip()
                    sut_mr = str(s1.get("sut_mr") or "").strip()
                    is_official_main = _is_report_official_main(s1)
                    is_custom_branch = not is_official_main
                    pm_s2 = s2.get("profile_metadata") if isinstance(s2.get("profile_metadata"), dict) else {}
                    llm_s2 = s2.get("llm") if isinstance(s2.get("llm"), dict) else {}
                    judge_s2 = s2.get("judge_llm") if isinstance(s2.get("judge_llm"), dict) else {}
                    cfg_fp = str(pm_s2.get("config_fingerprint") or s2.get("method_fingerprint") or "")[:12]
                    sut_model = str(llm_s2.get("model") or "")
                    judge_model = str(judge_s2.get("model") or pm_s2.get("judge_model") or sut_model)
                    batch_rows.append(
                        {
                            "run_date": str(s1.get("run_date") or date_dir.name)[:10],
                            "batch_id": date_dir.name,
                            "date_dir": date_dir.name,
                            "run_dir": os.path.relpath(run_dir, root),
                            "subject_id": str(s1.get("subject_id", "")),
                            "subject_name": str(s1.get("subject_name", "")),
                            "subject_type": str(s1.get("subject_type", "")),
                            "repository": repo_url,
                            "sut_ref": sut_ref,
                            "sut_mr": sut_mr,
                            "is_custom_branch": is_custom_branch,
                            "is_official_main": not is_custom_branch,
                            "config_group": str(s2.get("config_group", "")),
                            "config_fingerprint": cfg_fp,
                            "sut_model": sut_model,
                            "judge_model": judge_model,
                            "commit": str(s1.get("commit", ""))[:12],
                            "selection_key": selection_key,
                            "generated_at": str(report.get("generated_at") or ""),
                            "started_at": str(s1.get("started_at") or ""),
                            "completion_reason": str(s1.get("completion_reason") or ""),
                            "_sort_ts": sort_ts,
                            "is_complete": is_complete,
                            "planned_questions": planned,
                            "succeeded_questions": succeeded,
                            "overall_mean_score_percent": acc.get(
                                "overall_mean_score_percent"
                            ),
                            "binary_accuracy_percent": acc.get(
                                "binary_accuracy_percent"
                            ),
                            "evidence_recall_at_k_percent": diag_sum.get(
                                "evidence_recall_at_k_percent"
                            ),
                            "failure_diagnosis_counts": failure_diagnosis_counts,
                            "llm_total_tokens": all_llm.get("total_tokens"),
                            "embedding_total_tokens": all_embed.get("total_tokens"),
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
                            "llm_cache_hit_rate_percent": llm_cache.get(
                                "hit_rate_percent"
                            ),
                            "embedding_cache_hit_rate_percent": embed_cache.get(
                                "item_hit_rate_percent"
                            ),
                            "report_json": os.path.relpath(json_path, root),
                            "report_md": os.path.relpath(md_path, root)
                            if md_path.is_file()
                            else None,
                            "report_html": os.path.relpath(html_path, root)
                            if html_path.is_file()
                            else None,
                            "has_summary": (date_dir / "daily-summary.html").is_file(),
                        }
                    )
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
            agent_rows = [
                item for item in batch_rows if item.get("subject_id") == "agent_memory"
            ]
            batch_non_official = suite_marked_non_official or (
                bool(agent_rows)
                and all(not bool(item.get("is_official_main", True)) for item in agent_rows)
            )
            if batch_non_official:
                for item in batch_rows:
                    item["is_official_main"] = False
                    item["is_custom_branch"] = True
                    if suite_is_profile_suite:
                        item["is_profile_suite"] = True
            rows.extend(batch_rows)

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
    # Separate primary daily trend rows (latest complete official non-smoke run per date/subject/config/selection)
    # from superseded same-day reruns, smoke runs, and incomplete/failed attempts.
    def _is_smoke_row(r: dict[str, Any]) -> bool:
        skey = str(r.get("selection_key") or "").strip().lower()
        rdir = str(r.get("run_dir") or "").strip().lower()
        planned_q = r.get("planned_questions")
        if rdir.endswith(("__smoke", "-smoke", "__mini8", "-mini8")):
            return True
        if skey and any(tok in skey for tok in ("smoke", "mini", "console-one", "one-")):
            return True
        if isinstance(planned_q, int) and 0 < planned_q <= 16:
            return True
        return False

    latest_complete_idx_by_day_group: dict[tuple[str, str, str, str], int] = {}
    for idx, row in enumerate(rows):
        row.pop("_sort_ts", None)
        row["is_smoke"] = _is_smoke_row(row)
        if row["is_complete"] and not row.get("is_custom_branch") and not row["is_smoke"]:
            day_key = (
                row["run_date"],
                row["subject_id"],
                row["config_group"],
                row["selection_key"],
            )
            latest_complete_idx_by_day_group[day_key] = idx

    primary_indices = set(latest_complete_idx_by_day_group.values())
    primary_rows: list[dict[str, Any]] = []
    archived_rows: list[dict[str, Any]] = []
    prev_score_by_group: dict[tuple[str, str, str], float] = {}
    for idx, row in enumerate(rows):
        group = (row["subject_id"], row["config_group"], row["selection_key"])
        score = row.get("overall_mean_score_percent")
        if idx in primary_indices:
            prev = prev_score_by_group.get(group)
            if isinstance(score, (int, float)) and not isinstance(score, bool):
                row["delta_mean_score_percent"] = (
                    round(float(score) - float(prev), 2)
                    if isinstance(prev, (int, float))
                    else None
                )
                prev_score_by_group[group] = float(score)
            else:
                row["delta_mean_score_percent"] = None
            row["is_primary_daily_run"] = True
            primary_rows.append(row)
        else:
            row["delta_mean_score_percent"] = None
            row["is_primary_daily_run"] = False
            if row.get("is_profile_suite"):
                row["archive_reason"] = "对比实验/参数扫描（不纳入主趋势）"
            elif row.get("is_custom_branch"):
                label = row.get("sut_ref") or row.get("repository") or "自定义分支"
                row["archive_reason"] = f"自定义分支/Fork（{label}）"
            elif row.get("is_smoke"):
                row["archive_reason"] = "冒烟/迷你集（不纳入主趋势）"
            else:
                row["archive_reason"] = (
                    "已被同日更新运行替代" if row["is_complete"] else "未完成/失败"
                )
            archived_rows.append(row)

    return {
        "schema_version": 1,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "reports_root": str(root),
        "date_count": len({r["run_date"] for r in rows}),
        "report_count": len(rows),
        "primary_report_count": len(primary_rows),
        "archived_report_count": len(archived_rows),
        "rows": rows,
        "primary_rows": primary_rows,
        "archived_rows": archived_rows,
    }


def render_daily_trend_markdown(trend: Mapping[str, Any]) -> str:
    def _fmt(v: Any, suffix: str = "", *, signed: bool = False) -> str:
        if v is None or v == "":
            return "—"
        if isinstance(v, float):
            prefix = "+" if signed and v > 0 else ""
            return f"{prefix}{v:.2f}{suffix}"
        if isinstance(v, int):
            return f"{v:,}{suffix}"
        return f"{v}{suffix}"

    def _trend_row_cells(
        row: Mapping[str, Any], *, include_reason: bool = False
    ) -> list[str]:
        links = []
        if row.get("report_html"):
            links.append(f"[HTML]({row['report_html']})")
        if row.get("report_md"):
            links.append(f"[MD]({row['report_md']})")
        if row.get("report_json"):
            links.append(f"[JSON]({row['report_json']})")
        done = (
            f"{row.get('succeeded_questions', 0)}/{row.get('planned_questions', 0)}"
            if row.get("planned_questions") is not None
            else "—"
        )
        cells = [
            row["run_date"],
            row["subject_name"] or row["subject_id"],
            row["config_group"],
            f"`{row['selection_key']}`" if row.get("selection_key") else "—",
            f"`{row['commit']}`" if row["commit"] else "—",
            done,
            _fmt(row.get("overall_mean_score_percent"), "%"),
        ]
        if include_reason:
            cells.append(str(row.get("archive_reason") or "—"))
        else:
            cells.append(_fmt(row.get("delta_mean_score_percent"), "%", signed=True))
        ret_pair = (
            f"{_fmt(row.get('retrieval_p50_ms'))} / {_fmt(row.get('retrieval_p95_ms'))}"
            if (row.get("retrieval_p50_ms") is not None or row.get("retrieval_p95_ms") is not None)
            else "—"
        )
        write_cell = (
            (
                f"{_fmt(row.get('add_turn_p50_ms'))} / 均摊 {_fmt(row.get('add_effective_turn_ms'))} (异步)"
                if row.get("write_mode") == "async"
                else _fmt(row.get("add_turn_p50_ms"))
            )
            if row.get("add_turn_p50_ms") is not None
            else (
                f"均摊 {_fmt(row.get('add_effective_turn_ms'))}"
                if row.get("add_effective_turn_ms") is not None
                else "—"
            )
        )
        cells.extend(
            [
                ret_pair,
                write_cell,
                _fmt(row.get("llm_total_tokens")),
                _fmt(row.get("total_wall_seconds")),
                _fmt(row.get("llm_cache_hit_rate_percent"), "%"),
                _fmt(row.get("embedding_cache_hit_rate_percent"), "%"),
                " · ".join(links) if links else "—",
            ]
        )
        return cells

    primary_rows = trend.get("primary_rows") or []
    archived_rows = trend.get("archived_rows") or []
    lines = [
        "# 每日评测历史趋势报告",
        "",
        f"> 更新时间：{trend['generated_at']} | 累计留存 {trend['date_count']} 天 / {trend['report_count']} 份评测报告"
        f"（主表展示每日最新完整运行共 {len(primary_rows)} 条；另归档同日历史与未完成记录 {len(archived_rows)} 条）",
        "",
    ]
    if primary_rows:
        lines.extend(
            [
                "| 评测日期 | 测试对象 | 配置组 | 样本集 | 代码版本 | 完成题数 | 总正确率 | 较上次变化 | 检索 P50/P95 (ms) | 写入 P50 (ms/turn) | LLM Token | 总耗时（秒） | LLM 缓存 | Embedding 缓存 | 详细报告 |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for row in reversed(primary_rows):
            lines.append(
                "| " + " | ".join(_md_escape(c) for c in _trend_row_cells(row)) + " |"
            )
    else:
        lines.append("尚无完整的评测运行记录。")

    if archived_rows:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>历史重跑与未完成/失败记录归档（共 {len(archived_rows)} 条，点击展开）</summary>",
                "",
                "| 评测日期 | 测试对象 | 配置组 | 样本集 | 代码版本 | 完成题数 | 总正确率 | 归档原因 | 检索 P50/P95 (ms) | 写入 P50 (ms/turn) | LLM Token | 总耗时（秒） | LLM 缓存 | Embedding 缓存 | 详细报告 |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for row in reversed(archived_rows):
            lines.append(
                "| "
                + " | ".join(
                    _md_escape(c) for c in _trend_row_cells(row, include_reason=True)
                )
                + " |"
            )
        lines.extend(["", "</details>"])
    lines.append("")
    return "\n".join(lines)


def write_daily_trend(reports_root: Path) -> dict[str, str]:
    root = Path(reports_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    trend = build_daily_trend(root)
    json_path = root / "daily-trend.json"
    md_path = root / "daily-trend.md"
    from report_theme import sanitize_json_value

    _atomic_write(
        json_path,
        json.dumps(sanitize_json_value(trend), ensure_ascii=False, indent=2, allow_nan=False) + "\n",
    )
    _atomic_write(md_path, render_daily_trend_markdown(trend))
    html_path = root / "daily-trend.html"
    _atomic_write(html_path, render_daily_trend_html(trend))
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
        "html_path": str(html_path.resolve()),
    }


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _evaluate_post_run_regressions(
    reports_root: Path,
    date_dir: Path,
    entries: Sequence[Mapping[str, Any]],
    *,
    max_score_drop_pct: float = 2.0,
) -> list[dict[str, Any]]:
    """Compare each finished target against its latest prior run and emit alerts on regression."""
    trend_path = reports_root / "daily-trend.json"
    if not trend_path.is_file():
        return []
    try:
        trend_doc = json.loads(trend_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    all_rows = trend_doc.get("rows") if isinstance(trend_doc, dict) else None
    if not isinstance(all_rows, list) or not all_rows:
        return []

    alerts: list[dict[str, Any]] = []
    root_resolved = reports_root.resolve()
    date_resolved = date_dir.resolve()
    for entry in entries:
        if not entry.get("report_json"):
            continue
        try:
            cur_dir = (date_resolved / str(entry["output_dir"])).resolve()
            cur_rel = os.path.relpath(cur_dir, root_resolved)
            cur_row = next(
                (r for r in all_rows if isinstance(r, dict) and r.get("run_dir") == cur_rel),
                None,
            )
            if cur_row is None or cur_row.get("is_custom_branch"):
                continue
            group_key = (
                str(cur_row.get("subject_id") or ""),
                str(cur_row.get("config_group") or ""),
                str(cur_row.get("selection_key") or ""),
            )
            cur_idx = next(
                (i for i, r in enumerate(all_rows) if isinstance(r, dict) and r.get("run_dir") == cur_rel),
                len(all_rows),
            )
            prior_before = [
                all_rows[i]
                for i in range(cur_idx)
                if isinstance(all_rows[i], dict)
                and not all_rows[i].get("is_custom_branch")
                and all_rows[i].get("run_dir") != cur_rel
                and (
                    str(all_rows[i].get("subject_id") or ""),
                    str(all_rows[i].get("config_group") or ""),
                    str(all_rows[i].get("selection_key") or ""),
                )
                == group_key
                and _safe_nonneg_int(all_rows[i].get("succeeded_questions")) > 0
                and str(all_rows[i].get("run_date") or "") <= str(cur_row.get("run_date") or "")
            ]
            if not prior_before:
                continue
            complete_priors = [r for r in prior_before if r.get("is_complete")]
            prev_row = complete_priors[-1] if complete_priors else prior_before[-1]
            prev_dir = (root_resolved / str(prev_row["run_dir"])).resolve()
            diff_doc = diff_runs(
                prev_dir,
                cur_dir,
                max_score_drop_pct=max_score_drop_pct,
            )
            if diff_doc.get("regression_gate", {}).get("passed", True):
                continue
            diff_paths = write_daily_diff(diff_doc, cur_dir, stem="regression-diff")
            payload = build_regression_webhook_payload(diff_doc, diff_paths=diff_paths)
            payload["target_id"] = str(entry.get("target_id") or "")
            payload["base_run_dir"] = str(prev_row.get("run_dir") or "")
            payload["head_run_dir"] = cur_rel
            alerts.append(payload)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return alerts


def _file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _validate_frozen_dir(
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
            f"expected config_sha256={expected_config_sha[:12]}, found {actual_sha[:12] or 'missing'}"
        )
    actual_gran = str(manifest.get("longmemeval_granularity", ""))
    if actual_gran and actual_gran != expected_granularity:
        raise RuntimeError(
            f"Frozen selection granularity mismatch at {frozen_dir}: "
            f"expected {expected_granularity!r}, found {actual_gran!r}"
        )
    sources = manifest.get("sources")
    if not isinstance(sources, dict) or not sources:
        raise RuntimeError(
            f"Invalid frozen selection manifest at {manifest_path}: missing sources"
        )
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


def _finalize_stale_run_status(
    out_dir: Path,
    *,
    status: str,
    elapsed_seconds: float,
    error: str | None = None,
) -> None:
    """Ensure run-status.json never stays frozen in 'running'/'preflight' after process exit."""
    status_path = out_dir / "run-status.json"
    if not status_path.is_file():
        return
    try:
        doc = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(doc, dict):
        return
    raw_state = str(doc.get("state") or "").strip().lower()
    if raw_state not in {"", "running", "preflight"}:
        return
    terminal = "interrupted" if status in {"interrupted", "time_boxed"} else "failed"
    doc["state"] = terminal
    doc["completion_reason"] = terminal
    doc["updated_at"] = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    doc["elapsed_seconds"] = round(max(0.0, float(elapsed_seconds)), 2)
    if not doc.get("note"):
        doc["note"] = (
            "评测进程已中断；保留本次运行产物。"
            if terminal == "interrupted"
            else str(error or "评测执行失败。")
        )
    try:
        _atomic_write(status_path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass


def _terminate_process_group(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str],
    *,
    grace_seconds: float = 15.0,
) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.terminate()
    try:
        proc.wait(timeout=max(0.5, grace_seconds))
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.kill()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def _default_subprocess_exec(cmd: Sequence[str], cwd: Path, env: dict[str, str]) -> int:
    hard_deadline_raw = env.get("_MINI8_SUBPROCESS_HARD_DEADLINE", "").strip()
    hard_deadline = float(hard_deadline_raw) if hard_deadline_raw else None
    child_env = {k: v for k, v in env.items() if k != "_MINI8_SUBPROCESS_HARD_DEADLINE"}
    proc = subprocess.Popen(
        list(cmd), cwd=str(cwd), env=child_env, start_new_session=True
    )
    prev_sigterm = None

    def _on_sigterm(_signum: int, _frame: object) -> None:
        _terminate_process_group(proc)
        raise KeyboardInterrupt("Received SIGTERM")

    try:
        if signal.getsignal(signal.SIGTERM) is not None:
            prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    except ValueError:
        prev_sigterm = None

    try:
        if hard_deadline is not None:
            remaining = max(0.0, hard_deadline - time.time())
            try:
                return int(proc.wait(timeout=remaining))
            except subprocess.TimeoutExpired:
                _terminate_process_group(proc)
                return 3
        return int(proc.wait())
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc)
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError:
                pass


def run_daily_suite(
    suite: DailySuiteConfig,
    *,
    run_date: str,
    reports_root: Path,
    target_ids: tuple[str, ...] = (),
    subjects: tuple[str, ...] = (),
    config_groups: tuple[str, ...] = (),
    include_disabled: bool = False,
    run_tag: str = "",
    fail_fast: bool = False,
    retry_failed: bool = False,
    frozen_dir_override: Path | None = None,
    max_wall_hours: float | None = None,
    deadline_at: str | None = None,
    target_max_wall_hours: float | None = None,
    timebox_grace_seconds: float | None = None,
    keep_backend_data: bool | None = None,
    prune_keep_days: int | None = None,
    executor: Callable[
        [Sequence[str], Path, dict[str, str]], int
    ] = _default_subprocess_exec,
) -> tuple[int, dict[str, Any]]:
    targets = suite.select_targets(
        target_ids=target_ids,
        subjects=subjects,
        config_groups=config_groups,
        include_disabled=include_disabled,
    )
    if not targets:
        raise SystemExit("No targets matched selection.")

    reports_root = reports_root.resolve()
    reports_root.mkdir(parents=True, exist_ok=True)
    date_dir = (reports_root / run_date).resolve()
    # Global cross-day lock prevents yesterday's unfinished run from overlapping today's trigger.
    # Acquire lock before creating date_dir so rejected overlapping invocations leave no empty dirs.
    lock_path = reports_root / ".daily-suite.lock"

    with lock_path.open("a") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"Another daily suite run is already active ({lock_path})")

        date_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        model_envs = json.loads(env.pop("MINI8_TARGET_MODEL_KEYS", "{}"))

        def target_environment(target: TargetConfig) -> dict[str, str]:
            child = env.copy()
            if model_envs:
                overrides = model_envs[target.profile_metadata["model_profile_id"]]
                if overrides.get("API_KEY"):
                    child.pop("MINI8_PROVIDER_KEYS_FILE", None)
                    child.pop("MINI8_PROVIDER_KEYS", None)
                child.update(overrides)
            return child

        py = sys.executable
        frozen_override = frozen_dir_override.resolve() if frozen_dir_override else None
        # Keyed by (sampling_config_sha256, longmemeval_granularity) so 8-question smoke
        # and 390-question daily selections can never cross-contaminate on the same day.
        prepared_frozen_by_contract: dict[tuple[str, str], Path] = {}
        entries: list[dict[str, Any]] = []
        any_failed = False
        any_time_boxed = False

        effective_max_hours = (
            float(max_wall_hours)
            if max_wall_hours is not None
            else float(os.getenv("DAILY_MAX_WALL_HOURS", "0") or "0")
        )
        effective_deadline_at = (
            str(deadline_at).strip()
            if deadline_at is not None
            else os.getenv("DAILY_DEADLINE_AT", "").strip()
        )
        effective_target_max_hours = (
            float(target_max_wall_hours)
            if target_max_wall_hours is not None
            else float(os.getenv("DAILY_TARGET_MAX_WALL_HOURS", "0") or "0")
        )
        effective_grace = (
            float(timebox_grace_seconds)
            if timebox_grace_seconds is not None
            else float(os.getenv("DAILY_TIMEBOX_GRACE_SECONDS", "300") or "300")
        )
        target_time_limit_seconds: float | None = (
            effective_target_max_hours * 3600.0
            if effective_target_max_hours > 0
            else None
        )
        suite_started_epoch = time.time()
        suite_tz = ZoneInfo(suite.timezone) if suite.timezone else SHANGHAI_TZ
        max_hours_deadline: float | None = (
            suite_started_epoch + effective_max_hours * 3600.0
            if effective_max_hours > 0
            else None
        )
        clock_deadline: float | None = (
            resolve_deadline_at_epoch(
                effective_deadline_at, now_epoch=suite_started_epoch, tz=suite_tz
            )
            if effective_deadline_at
            else None
        )
        deadline_candidates = [
            d for d in (max_hours_deadline, clock_deadline) if d is not None
        ]
        hard_deadline: float | None = (
            min(deadline_candidates) if deadline_candidates else None
        )
        time_limit_seconds: float | None = (
            max(0.0, hard_deadline - suite_started_epoch)
            if hard_deadline is not None
            else None
        )
        soft_deadline: float | None = (
            max(
                suite_started_epoch,
                hard_deadline - min(max(0.0, effective_grace), time_limit_seconds * 0.5),
            )
            if hard_deadline is not None and time_limit_seconds is not None
            else None
        )
        logical_run_date = run_date[:10]

        def _contract_key(t: TargetConfig) -> tuple[str, str]:
            return (_file_sha256(t.sampling_config), t.longmemeval_granularity)

        def _ensure_competitor_frozen_dir(target: TargetConfig) -> Path:
            cfg_sha, gran = _contract_key(target)
            if frozen_override is not None:
                _validate_frozen_dir(
                    frozen_override,
                    expected_config_sha=cfg_sha,
                    expected_granularity=gran,
                )
                return frozen_override

            existing_prepared = prepared_frozen_by_contract.get((cfg_sha, gran))
            if existing_prepared is not None:
                _validate_frozen_dir(
                    existing_prepared,
                    expected_config_sha=cfg_sha,
                    expected_granularity=gran,
                )
                return existing_prepared

            validated_tag = _validate_run_tag(run_tag)
            tag_suffix = f"_{validated_tag}" if validated_tag else ""
            shared = date_dir / f"_frozen_selection_{cfg_sha[:8]}_{gran}{tag_suffix}"
            has_existing_state = (
                (shared / "mini8-selection-manifest.json").is_file()
                or (shared / "artifacts/canonical/queries").is_dir()
                or (shared / "artifacts/canonical/histories").is_dir()
            )
            if has_existing_state:
                _validate_frozen_dir(
                    shared,
                    expected_config_sha=cfg_sha,
                    expected_granularity=gran,
                )
                prepared_frozen_by_contract[(cfg_sha, gran)] = shared
                return shared

            prep_target = next(
                (
                    t
                    for t in suite.targets
                    if t.subject_type == "agent_memory"
                    and t.sampling_config == target.sampling_config
                    and t.longmemeval_granularity == target.longmemeval_granularity
                ),
                None,
            ) or next(
                (t for t in suite.targets if t.subject_type == "agent_memory"), None
            )
            if prep_target is None:
                raise RuntimeError(
                    "Cannot auto-prepare frozen canonical fixtures without an agent_memory target or --frozen-dir"
                )
            # Competitor-only suites add a fixture-preparation target without a model binding.
            prep_env = target_environment(prep_target if prep_target.profile_metadata.get("model_profile_id") else target)
            prep_env["MINI8_SAMPLING_CONFIG"] = str(target.sampling_config)
            prep_rc = executor(
                [
                    py,
                    "-B",
                    str(HERE / "run.py"),
                    "prepare",
                    str(shared),
                    "--suite-config",
                    str(suite.config_path),
                    "--target",
                    prep_target.id,
                    "--run-date",
                    logical_run_date,
                ],
                HERE,
                prep_env,
            )
            if prep_rc != 0:
                raise RuntimeError(
                    f"Failed to prepare shared frozen selection (exit {prep_rc})"
                )
            _validate_frozen_dir(
                shared,
                expected_config_sha=cfg_sha,
                expected_granularity=gran,
            )
            prepared_frozen_by_contract[(cfg_sha, gran)] = shared
            return shared

        interrupted_by_signal = False
        for target in targets:
            out_dir = _allocate_append_only_out_dir(
                date_dir, target, run_tag=run_tag, retry_failed=retry_failed
            )
            snapshot = target.profile_metadata.get("config_snapshot")
            if snapshot:
                template = str(Path(os.getenv("MINI8_KIT", HERE.parent)) / "template")
                if template not in sys.path:
                    sys.path.insert(0, template)
                from evaluation.storage.profile_yaml import read_snapshot, write_once
                data = read_snapshot(suite.config_path.parent / "snapshots" / target.id, snapshot)
                write_once(out_dir / snapshot["file"], data)
            if soft_deadline is not None and time.time() >= soft_deadline:
                any_time_boxed = True
                entries.append(
                    _summarize_report_for_index(
                        out_dir,
                        date_dir=date_dir,
                        target_id=target.id,
                        status="skipped_time_boxed",
                        exit_code=3,
                        elapsed_seconds=0.0,
                        error=f"Skipped because suite reached {effective_max_hours:.2f}h time-box",
                    )
                )
                merged_entries = _merge_date_index_entries(date_dir, entries)
                write_daily_index(date_dir, run_date=run_date, entries=merged_entries)
                continue

            started = time.perf_counter()
            target_started_epoch = time.time()
            effective_target_hard: float | None = hard_deadline
            effective_target_limit: float | None = time_limit_seconds
            if target_time_limit_seconds is not None:
                per_target_hard = target_started_epoch + target_time_limit_seconds
                if effective_target_hard is None or per_target_hard < effective_target_hard:
                    effective_target_hard = per_target_hard
                    effective_target_limit = target_time_limit_seconds
            effective_target_soft: float | None = (
                max(
                    target_started_epoch,
                    effective_target_hard
                    - min(
                        max(0.0, effective_grace),
                        max(0.0, effective_target_hard - target_started_epoch) * 0.5,
                    ),
                )
                if effective_target_hard is not None
                else None
            )
            rc = 1
            err_msg: str | None = None
            target_env = target_environment(target)
            try:
                if target.subject_type == "agent_memory":
                    if retry_failed:
                        raise RuntimeError(
                            "--retry-failed is supported for competitor targets only; "
                            "for agent_memory failed jobs, use template/evaluation/scripts/canonical_retry.py "
                            "(to clean failed memory stores & archive audit evidence before requeuing) "
                            "or rerun without --retry-failed into a new append-only directory"
                        )
                    out_dir.mkdir(parents=True, exist_ok=True)
                    backend_mode = (
                        target_env.get("MINI8_BACKEND_MODE", "").strip().lower()
                    )
                    effective_keep_data = (
                        bool(keep_backend_data)
                        if keep_backend_data is not None
                        else target_env.get("MINI8_KEEP_BACKEND_DATA", "")
                        .strip()
                        .lower()
                        in {"1", "true", "yes", "on"}
                    )
                    use_ephemeral = backend_mode == "ephemeral-docker"
                    reuse_lease = None
                    reused_seed_dir: Path | None = None
                    snapshot_staging_dir: Path | None = None
                    fp_info: dict[str, Any] | None = None
                    reuse_policy = None
                    cache_dir_for_reuse = Path(
                        target_env.get("MINI8_CACHE_DIR")
                        or (HERE / "cache")
                    )
                    if use_ephemeral and executor is _default_subprocess_exec:
                        template_dir = str(
                            Path(os.getenv("MINI8_KIT", HERE.parent)) / "template"
                        )
                        if template_dir not in sys.path:
                            sys.path.insert(0, template_dir)
                        from evaluation.control.history_store_cache import (
                            copy_snapshot_backend_data,
                            lookup_snapshot,
                            probe_construction_fingerprint,
                            publish_snapshot,
                            resolve_history_store_policy,
                        )

                        reuse_policy = resolve_history_store_policy(
                            llm_cache_mode=target.cache.llm_cache_mode,
                        )
                        if reuse_policy.allow_read or reuse_policy.allow_write:
                            fp_cmd = [
                                py,
                                "-B",
                                str(HERE / "run.py"),
                                "fingerprint",
                                str(out_dir),
                                "--suite-config",
                                str(suite.config_path),
                                "--target",
                                target.id,
                                "--run-date",
                                logical_run_date,
                            ]
                            fp_info = probe_construction_fingerprint(
                                fp_cmd, cwd=HERE, env=target_env
                            )
                            if fp_info and fp_info.get("eligible"):
                                if reuse_policy.allow_read:
                                    reuse_lease = lookup_snapshot(
                                        cache_dir_for_reuse,
                                        str(fp_info["construction_fingerprint"]),
                                        sut_commit=str(fp_info.get("sut_commit") or ""),
                                        backend_image=str(fp_info.get("backend_image") or ""),
                                        expected_history_ids=fp_info.get("history_ids") or (),
                                    )
                                if reuse_lease is not None:
                                    reused_seed_dir = copy_snapshot_backend_data(
                                        reuse_lease.snapshot,
                                        out_dir / ".reused-backend-data",
                                    )
                                    target_env["MINI8_REUSED_HISTORY_STORE_DIR"] = str(
                                        reuse_lease.snapshot.snapshot_dir
                                    )
                                elif reuse_policy.allow_write:
                                    snapshot_staging_dir = (
                                        (out_dir / "backend-data")
                                        if effective_keep_data
                                        else (out_dir / ".history-snapshot-staging")
                                    )
                                    # Keep Milvus collections loaded so the sealed snapshot is query-ready on reuse.
                                    target_env["CANONICAL_RELEASE_MILVUS_COLLECTIONS"] = "0"
                    backend_ctx = (
                        ephemeral_backend(
                            out_dir,
                            target_id=target.id,
                            keep_data=bool(
                                effective_keep_data or snapshot_staging_dir is not None
                            ),
                            seed_data_dir=reused_seed_dir,
                            data_dir_override=snapshot_staging_dir,
                        )
                        if use_ephemeral
                        else nullcontext(None)
                    )
                    backend_entered = False
                    try:
                        with backend_ctx as backend_ep:
                            backend_entered = use_ephemeral
                            if backend_ep is not None:
                                target_env.update(backend_ep.env_overrides())
                            prep_cmd = [
                                py,
                                "-B",
                                str(HERE / "run.py"),
                                "prepare",
                                str(out_dir),
                                "--suite-config",
                                str(suite.config_path),
                                "--target",
                                target.id,
                                "--run-date",
                                logical_run_date,
                            ]
                            rc = executor(prep_cmd, HERE, target_env)
                            if rc == 0:
                                ckey = _contract_key(target)
                                if ckey not in prepared_frozen_by_contract:
                                    prepared_frozen_by_contract[ckey] = out_dir
                                run_cmd = [
                                    py,
                                    "-B",
                                    str(HERE / "run.py"),
                                    "run",
                                    str(out_dir),
                                    "--suite-config",
                                    str(suite.config_path),
                                    "--target",
                                    target.id,
                                    "--run-date",
                                    logical_run_date,
                                ]
                                if (
                                    effective_target_soft is not None
                                    and effective_target_hard is not None
                                ):
                                    run_cmd.extend(
                                        [
                                            "--deadline-epoch",
                                            str(effective_target_soft),
                                            "--hard-deadline-epoch",
                                            str(effective_target_hard),
                                            "--time-limit-seconds",
                                            str(effective_target_limit),
                                        ]
                                    )
                                    # Allow run.py's own hard deadline + report generation to complete.
                                    target_env["_MINI8_SUBPROCESS_HARD_DEADLINE"] = str(
                                        effective_target_hard + 180.0
                                    )
                                rc = executor(run_cmd, HERE, target_env)
                    finally:
                        if reuse_lease is not None:
                            reuse_lease.close()
                        if reused_seed_dir is not None and reused_seed_dir.exists():
                            shutil.rmtree(reused_seed_dir, ignore_errors=True)
                        if (
                            snapshot_staging_dir is not None
                            and fp_info is not None
                            and reuse_policy is not None
                            and reuse_policy.allow_write
                            and not interrupted_by_signal
                        ):
                            try:
                                ident_path = out_dir / "mini8-run.json"
                                if ident_path.is_file():
                                    ident_doc = json.loads(
                                        ident_path.read_text(encoding="utf-8")
                                    )
                                    publish_snapshot(
                                        cache_dir_for_reuse,
                                        construction_fingerprint=str(
                                            fp_info["construction_fingerprint"]
                                        ),
                                        sut_commit=str(fp_info.get("sut_commit") or ""),
                                        backend_image=str(
                                            fp_info.get("backend_image") or ""
                                        ),
                                        source_run_id=str(ident_doc.get("run_id") or ""),
                                        run_dir=out_dir,
                                        backend_data_dir=snapshot_staging_dir,
                                        expected_history_ids=fp_info.get("history_ids")
                                        or (),
                                        policy=reuse_policy,
                                        move_backend_data=not effective_keep_data,
                                    )
                            except (OSError, ValueError):
                                pass
                        if (
                            snapshot_staging_dir is not None
                            and not effective_keep_data
                            and snapshot_staging_dir.exists()
                        ):
                            shutil.rmtree(snapshot_staging_dir, ignore_errors=True)
                        if backend_entered and not effective_keep_data:
                            spec_path = out_dir / "run-spec.json"
                            if spec_path.is_file():
                                try:
                                    spec_doc = json.loads(
                                        spec_path.read_text(encoding="utf-8")
                                    )
                                    if isinstance(spec_doc, dict):
                                        spec_doc["ephemeral_backend_destroyed"] = True
                                        _atomic_write(
                                            spec_path,
                                            json.dumps(
                                                spec_doc, ensure_ascii=False, indent=2
                                            )
                                            + "\n",
                                        )
                                except (OSError, ValueError):
                                    pass
                else:
                    out_dir.mkdir(parents=True, exist_ok=True)
                    active_frozen_dir = _ensure_competitor_frozen_dir(target)
                    if effective_target_hard is not None:
                        target_env["_MINI8_SUBPROCESS_HARD_DEADLINE"] = str(
                            effective_target_hard + 120.0
                        )
                    mem_cmd = [
                        py,
                        "-B",
                        str(HERE / "competitors/memory_run.py"),
                        "--suite-config",
                        str(suite.config_path),
                        "--target",
                        target.id,
                        "--frozen-dir",
                        str(active_frozen_dir),
                        "--out",
                        str(out_dir),
                        "--run-date",
                        logical_run_date,
                    ]
                    if effective_target_soft is not None:
                        mem_cmd.extend(
                            [
                                "--deadline-epoch",
                                str(effective_target_soft),
                                "--time-limit-seconds",
                                str(effective_target_limit),
                            ]
                        )
                    mem_rc = executor(mem_cmd, HERE, target_env)
                    if mem_rc in (0, 3):
                        score_env = dict(target_env)
                        if effective_target_hard is not None:
                            # Always grant at least 120s for score.py's status flush + report generation
                            # even if memory_run.py hit the hard deadline.
                            score_env["_MINI8_SUBPROCESS_HARD_DEADLINE"] = str(
                                max(effective_target_hard + 120.0, time.time() + 120.0)
                            )
                        score_cmd = [
                            py,
                            "-B",
                            str(HERE / "competitors/score.py"),
                            "--suite-config",
                            str(suite.config_path),
                            "--target",
                            target.id,
                            "--frozen-dir",
                            str(active_frozen_dir),
                            "--out",
                            str(out_dir),
                        ]
                        if retry_failed:
                            score_cmd.append("--retry-failed")
                        if effective_target_soft is not None:
                            score_cmd.extend(
                                [
                                    "--deadline-epoch",
                                    str(effective_target_soft),
                                    "--time-limit-seconds",
                                    str(effective_target_limit),
                                ]
                            )
                        score_rc = executor(score_cmd, HERE, score_env)
                        rc = 3 if (mem_rc == 3 or score_rc == 3) else score_rc
                    else:
                        rc = mem_rc
            except KeyboardInterrupt:
                rc = 3
                err_msg = "Interrupted by SIGTERM/SIGINT"
                interrupted_by_signal = True
                if target.subject_type == "competitor" and (
                    (out_dir / "run-spec.json").is_file()
                    or (out_dir / "identity.json").is_file()
                ):
                    try:
                        generate_report_for_run(
                            out_dir,
                            frozen_dir=active_frozen_dir
                            if "active_frozen_dir" in locals()
                            else None,
                            subject_type="competitor",
                        )
                    except Exception:
                        pass
            except Exception as exc:
                rc = 1
                err_msg = f"{type(exc).__name__}: {exc}"

            elapsed = time.perf_counter() - started
            if rc == 0:
                status = "succeeded"
            elif rc == 3:
                status = "time_boxed"
                any_time_boxed = True
            else:
                status = "failed"
                any_failed = True
            if interrupted_by_signal or rc != 0:
                _finalize_stale_run_status(
                    out_dir,
                    status="interrupted" if interrupted_by_signal else status,
                    elapsed_seconds=elapsed,
                    error=err_msg,
                )
            entries.append(
                _summarize_report_for_index(
                    out_dir,
                    date_dir=date_dir,
                    target_id=target.id,
                    status=status,
                    exit_code=rc,
                    elapsed_seconds=elapsed,
                    error=err_msg,
                )
            )
            merged_entries = _merge_date_index_entries(date_dir, entries)
            write_daily_index(date_dir, run_date=run_date, entries=merged_entries)
            if interrupted_by_signal:
                break
            if rc != 0 and fail_fast:
                break

        prev_sigterm = None
        try:
            prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        except (ValueError, OSError):
            pass
        regression_alerts: list[dict[str, Any]] = []
        try:
            _summary_doc, summary_paths = generate_daily_summary(
                date_dir, run_date=run_date
            )
            merged_entries = _merge_date_index_entries(date_dir, entries)
            index_paths = write_daily_index(
                date_dir, run_date=run_date, entries=merged_entries
            )
            trend_paths = write_daily_trend(reports_root)
            if not interrupted_by_signal:
                regression_drop_threshold = _env_nonneg_float(
                    "DAILY_REGRESSION_DROP_THRESHOLD_PCT", 2.0
                )
                regression_alerts = _evaluate_post_run_regressions(
                    reports_root,
                    date_dir,
                    entries,
                    max_score_drop_pct=regression_drop_threshold,
                )
        finally:
            if prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except (ValueError, OSError):
                    pass
        result_summary: dict[str, Any] = {
            "run_date": run_date,
            "date_dir": str(date_dir),
            "index": index_paths,
            "summary": summary_paths,
            "trend": trend_paths,
            "time_boxed": any_time_boxed,
            "max_wall_hours": effective_max_hours,
            "regression_alerts": regression_alerts,
            "entries": entries,
        }
        webhook_url = os.getenv("DAILY_NOTIFY_WEBHOOK_URL", "").strip()
        if webhook_url:
            suite_status = (
                "failed"
                if any_failed
                else ("time_boxed" if any_time_boxed else "succeeded")
            )
            result_summary["notification"] = _notify_webhook(
                webhook_url,
                payload={
                    "event": "daily_evaluation_completed",
                    "run_date": run_date,
                    "status": suite_status,
                    "target_count": len(entries),
                    "succeeded_targets": sum(
                        1 for e in entries if e["status"] == "succeeded"
                    ),
                    "time_boxed_targets": sum(
                        1
                        for e in entries
                        if e["status"] in {"time_boxed", "skipped_time_boxed"}
                    ),
                    "failed_targets": sum(
                        1 for e in entries if e["status"] == "failed"
                    ),
                    "regression_alert_count": len(regression_alerts),
                    "regression_alerts": regression_alerts,
                    "index_md": index_paths["markdown_path"],
                    "summary_md": summary_paths["markdown_path"],
                    "summary_html": summary_paths["html_path"],
                    "trend_md": trend_paths["markdown_path"],
                    "trend_html": trend_paths["html_path"],
                    "entries": [
                        {
                            "target_id": e["target_id"],
                            "status": e["status"],
                            "overall_mean_score_percent": e.get(
                                "overall_mean_score_percent"
                            ),
                            "llm_total_tokens": e.get("llm_total_tokens"),
                            "llm_cache_hit_rate_percent": e.get(
                                "llm_cache_hit_rate_percent"
                            ),
                            "embedding_cache_hit_rate_percent": e.get(
                                "embedding_cache_hit_rate_percent"
                            ),
                        }
                        for e in entries
                    ],
                },
            )
        final_code = 1 if any_failed else (3 if any_time_boxed else 0)
        if (
            not interrupted_by_signal
            and prune_keep_days is not None
            and prune_keep_days >= 1
        ):
            try:
                result_summary["retention_prune"] = prune_reports_root(
                    reports_root,
                    keep_days=prune_keep_days,
                    apply=True,
                    as_of=logical_run_date,
                    acquire_lock=False,
                )
            except (Exception, SystemExit) as exc:
                result_summary["retention_prune"] = {
                    "error": f"{type(exc).__name__}: {exc}",
                }
        return final_code, result_summary


def _is_loopback_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url if "://" in url else f"http://{url}")
    host = (parsed.hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _should_trust_env(url: str) -> bool:
    mode = os.getenv("MINI8_HTTP_TRUST_ENV", "auto").strip().lower() or "auto"
    if mode in {"1", "true", "yes", "on"}:
        return True
    if mode in {"0", "false", "no", "off"}:
        return False
    return not _is_loopback_url(url)


def _tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_endpoint_host_port(url: str, *, default_port: int) -> tuple[str, int, str]:
    """Parse (host, port, addr) respecting explicit http(80)/https(443) default ports."""
    raw = url.strip()
    if not raw:
        raise ValueError("empty endpoint URL")
    has_scheme = "://" in raw
    parsed = urllib.parse.urlparse(raw if has_scheme else f"//{raw}")
    host = parsed.hostname
    if not host:
        raise ValueError(f"missing host in endpoint URL: {raw!r}")
    port = parsed.port
    if port is None:
        if has_scheme:
            if parsed.scheme == "https":
                port = 443
            elif parsed.scheme == "http":
                port = 80
            else:
                port = default_port
        else:
            port = default_port
    return host, int(port), f"{host}:{port}"


def _endpoint_tcp_reachable(url: str, *, default_port: int) -> tuple[bool, str, str]:
    try:
        host, port, addr = _parse_endpoint_host_port(url, default_port=default_port)
    except ValueError as exc:
        return False, url.strip() or "invalid", f"invalid endpoint URL ({exc})"
    ok = _tcp_reachable(host, port)
    return ok, addr, url


def _probe_embedding_endpoint(url: str) -> tuple[bool, str, str]:
    """Check embedding service reachability (TCP for loopback; proxy-aware HTTP for remote APIs)."""
    try:
        host, port, addr = _parse_endpoint_host_port(url, default_port=11434)
    except ValueError as exc:
        return False, url.strip() or "invalid", f"invalid endpoint URL ({exc})"
    if _is_loopback_url(url):
        ok = _tcp_reachable(host, port)
        return ok, addr, url

    probe_url = url.rstrip("/") + "/models"
    embed_key = os.getenv("EMBED_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {embed_key}"} if embed_key else {}
    trust_env = _should_trust_env(url)
    try:
        import httpx

        with httpx.Client(
            timeout=5.0, trust_env=trust_env, follow_redirects=False
        ) as client:
            resp = client.get(probe_url, headers=headers)
            code = int(resp.status_code)
    except ImportError:
        req = urllib.request.Request(probe_url, headers=headers, method="GET")
        opener = (
            urllib.request.build_opener()
            if trust_env
            else urllib.request.build_opener(urllib.request.ProxyHandler({}))
        )
        try:
            with opener.open(req, timeout=5.0) as resp:
                code = int(resp.status)
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
        except Exception as exc:
            return False, addr, f"{url} ({type(exc).__name__}: {exc})"
    except Exception as exc:
        return False, addr, f"{url} ({type(exc).__name__}: {exc})"

    if code in {401, 403}:
        return False, addr, f"{url} (HTTP {code}: check EMBED_API_KEY)"
    if code < 500:
        return True, addr, f"{url} (HTTP {code})"
    return False, addr, f"{url} (HTTP {code})"


def _required_dataset_files(
    sampling_path: Path,
) -> tuple[list[tuple[str, Path]], str | None]:
    """Return (required relative dataset file paths, parse_error) for a sampling YAML."""
    mapping: dict[str, list[Path]] = {
        "longmemeval": [Path("longmemeval_s_cleaned.json")],
        "locomo_refined": [
            Path("locomo/data/public/questions.jsonl"),
            Path("locomo/data/public/conversations.jsonl"),
        ],
        "personamem": [Path("personamem/benchmark/text/benchmark.csv")],
        "beam": [Path("beam/data/100K-00000-of-00001.parquet")],
    }
    if not sampling_path.is_file():
        return [], None
    try:
        doc = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [], f"failed to parse sampling YAML: {type(exc).__name__}: {exc}"
    if not isinstance(doc, dict):
        return [], "sampling YAML root must be a mapping"
    sampling_section = doc.get("sampling")
    if not isinstance(sampling_section, dict):
        return [], "sampling YAML missing 'sampling' mapping"
    sources = sampling_section.get("sources")
    if not isinstance(sources, dict) or not sources:
        return [], "sampling YAML missing non-empty 'sampling.sources' mapping"
    needed: list[tuple[str, Path]] = []
    for src in sorted(sources):
        for rel in mapping.get(str(src), ()):
            needed.append((str(src), rel))
    return needed, None


def run_preflight(
    suite: DailySuiteConfig,
    targets: Sequence[TargetConfig],
    *,
    check_services: bool = False,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    key_count = 0
    keys_file = os.getenv("MINI8_PROVIDER_KEYS_FILE", "").strip()
    if keys_file and Path(keys_file).is_file():
        key_count += sum(
            1
            for line in Path(keys_file).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
    raw_multi = os.getenv("MINI8_PROVIDER_KEYS", "").strip()
    if raw_multi:
        key_count += sum(
            1
            for chunk in raw_multi.replace("\n", ",").split(",")
            if chunk.strip() and not chunk.strip().startswith("#")
        )
    api_key = (os.getenv("API_KEY") or os.getenv("MINI8_PROVIDER_KEY") or "").strip()
    if api_key and key_count == 0:
        key_count = 1
    _add(
        "provider_key",
        key_count > 0,
        f"present ({key_count} key{'s' if key_count != 1 else ''})"
        if key_count > 0
        else "missing API_KEY / MINI8_PROVIDER_KEY / MINI8_PROVIDER_KEYS_FILE",
    )

    data_raw = os.getenv("MINI8_DATA", "").strip()
    data_dir = Path(data_raw) if data_raw else None
    _add(
        "datasets_dir",
        bool(data_dir and data_dir.is_dir()),
        str(data_dir) if data_dir else "MINI8_DATA unset",
    )

    cache_raw = os.getenv("MINI8_CACHE_DIR", "").strip()
    _add(
        "cache_dir_configured",
        bool(cache_raw),
        cache_raw or "MINI8_CACHE_DIR unset",
    )

    required_files: dict[tuple[str, Path], None] = {}
    for target in targets:
        _add(
            f"sampling:{target.id}",
            target.sampling_config.is_file(),
            str(target.sampling_config),
        )
        if target.sampling_config.is_file():
            items, parse_err = _required_dataset_files(target.sampling_config)
            if parse_err is not None:
                _add(
                    f"sampling_valid:{target.id}",
                    False,
                    f"{target.sampling_config}: {parse_err}",
                )
            else:
                for item in items:
                    required_files[item] = None

    if data_dir and data_dir.is_dir():
        for src, rel in required_files:
            full = data_dir / rel
            _add(f"dataset_file:{src}:{rel.name}", full.is_file(), str(full))

    catalog_sources_present = False
    _extended_srcs = {
        "groupmembench",
        "halumem",
        "lifebench_zh",
        "perltqa_zh",
        "timlmembench_zh",
    }
    for target in targets:
        if not target.sampling_config.is_file():
            continue
        try:
            doc = yaml.safe_load(target.sampling_config.read_text(encoding="utf-8"))
            srcs = (doc or {}).get("sampling", {}).get("sources", {})
            if isinstance(srcs, dict) and any(s in _extended_srcs for s in srcs):
                catalog_sources_present = True
                break
        except Exception:
            continue
    if catalog_sources_present:
        kit_dir = Path(os.getenv("MINI8_KIT", str(HERE.parent))).resolve()
        cat_override = os.getenv("MINI8_DAILY_V1_CATALOG", "").strip()
        cat_dir = (
            Path(cat_override).resolve()
            if cat_override
            else (kit_dir / "datasets" / "daily-v1")
        )
        for fname in (
            "daily-v1-manifest.json",
            "daily-v1-queries.csv",
            "daily-v1-query-details.jsonl",
            "daily-v1-histories.csv",
        ):
            fpath = cat_dir / fname
            _add(f"dataset_file:daily_v1_catalog:{fname}", fpath.is_file(), str(fpath))

    if any(t.subject_type == "agent_memory" for t in targets):
        sut_raw = os.getenv("MINI8_SUT", "").strip()
        sut_dir = Path(sut_raw) if sut_raw else None
        _add(
            "sut_dir",
            bool(sut_dir and sut_dir.is_dir()),
            str(sut_dir) if sut_dir else "MINI8_SUT unset",
        )

    bench_root = Path(
        os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")
    )
    work_raw = os.getenv("MINI8_WORK", "").strip()
    work_dir = Path(work_raw) if work_raw else (bench_root / "env")
    for target in targets:
        if target.subject_type != "competitor":
            continue
        adapter_name = str(target.system_params.get("adapter") or target.subject_name)
        repo_dir = work_dir / adapter_name
        _add(
            f"competitor_repo:{target.id}",
            repo_dir.is_dir(),
            str(repo_dir),
        )

    if check_services:
        embed_endpoints = sorted({t.embedding.endpoint for t in targets})
        for ep in embed_endpoints:
            ok, addr, detail = _probe_embedding_endpoint(ep)
            _add(f"service:embedding:{addr}", ok, detail)
        if any(t.subject_type == "agent_memory" for t in targets):
            backend_mode = os.getenv("MINI8_BACKEND_MODE", "").strip().lower()
            if backend_mode == "ephemeral-docker":
                ok_docker, detail_docker = check_ephemeral_docker_ready()
                _add("service:ephemeral-docker", ok_docker, detail_docker)
            else:
                redis_port_raw = os.getenv("REDIS_PORT", "").strip() or "16483"
                try:
                    redis_port = int(redis_port_raw)
                    if not (1 <= redis_port <= 65535):
                        raise ValueError("port out of range")
                    _add(
                        f"service:redis:127.0.0.1:{redis_port}",
                        _tcp_reachable("127.0.0.1", redis_port),
                        f"127.0.0.1:{redis_port}",
                    )
                except ValueError:
                    _add("service:redis", False, f"invalid REDIS_PORT={redis_port_raw!r}")
                es_raw = (
                    os.getenv("ES_HOSTS", "").strip()
                    or os.getenv("ES_URL", "").strip()
                    or "http://127.0.0.1:19200"
                )
                es_hosts = [item.strip() for item in es_raw.split(",") if item.strip()]
                if not es_hosts:
                    _add("service:elasticsearch", False, f"invalid ES_HOSTS={es_raw!r}")
                for es_url in es_hosts:
                    ok, addr, detail = _endpoint_tcp_reachable(es_url, default_port=9200)
                    _add(f"service:elasticsearch:{addr}", ok, detail)
                milvus_low = os.getenv("MILVUS_LOW", "").strip() or "http://127.0.0.1:19539"
                milvus_high = os.getenv("MILVUS_HIGH", "").strip() or milvus_low
                milvus_endpoints = list(dict.fromkeys((milvus_low, milvus_high)))
                for milvus_url in milvus_endpoints:
                    ok, addr, detail = _endpoint_tcp_reachable(
                        milvus_url, default_port=19530
                    )
                    _add(f"service:milvus:{addr}", ok, detail)

    ok = all(item["ok"] for item in checks)
    return {"ok": ok, "checks": checks}


def rebuild_reports_in_date_dir(
    date_dir: Path,
    *,
    frozen_dir: Path | None = None,
) -> dict[str, Any]:
    date_dir = date_dir.resolve()
    entries = []
    for child in sorted(date_dir.iterdir()):
        if (
            not child.is_dir()
            or child.name.startswith(".")
            or child.name.startswith("_")
        ):
            continue
        if not (
            (child / "run-spec.json").is_file()
            or (child / "artifacts/canonical/histories").is_dir()
            or (child / "identity.json").is_file()
        ):
            continue
        report, _paths = generate_report_for_run(child, frozen_dir=frozen_dir)
        acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
        ok = (
            acc["succeeded_questions"] == acc["planned_questions"]
            and acc["planned_questions"] > 0
        )
        entries.append(
            _summarize_report_for_index(
                child,
                date_dir=date_dir,
                target_id=child.name,
                status="succeeded" if ok else "completed_with_errors",
                exit_code=0 if ok else 1,
            )
        )
    _summary_doc, summary_paths = generate_daily_summary(
        date_dir, run_date=date_dir.name
    )
    index_paths = write_daily_index(date_dir, run_date=date_dir.name, entries=entries)
    trend_paths = (
        write_daily_trend(date_dir.parent)
        if _DATE_DIR_RE.match(date_dir.name)
        else None
    )
    return {
        "date_dir": str(date_dir),
        "rebuilt": len(entries),
        "index": index_paths,
        "summary": summary_paths,
        "trend": trend_paths,
    }


def main(argv: Sequence[str] | None = None) -> int:
    default_suite = Path(
        os.getenv("MINI8_SUITE_CONFIG", "").strip() or str(DEFAULT_SUITE)
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-config", type=Path, default=default_suite)
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_filter_args(
        p: argparse.ArgumentParser, *, default_date: str | None = None
    ) -> None:
        p.add_argument(
            "--date",
            default=default_date or _today_shanghai(),
            help="Run directory stamp YYYY-MM-DD or YYYY-MM-DD_HH-MM-SS (Asia/Shanghai)",
        )
        p.add_argument("--reports-root", type=Path, default=None)
        p.add_argument(
            "--target", action="append", default=[], help="Target id(s) to include"
        )
        p.add_argument(
            "--subject",
            action="append",
            default=[],
            help="Subject id(s)/name(s) to include",
        )
        p.add_argument(
            "--config-group",
            action="append",
            default=[],
            help="Config group(s) to include",
        )
        p.add_argument("--include-disabled", action="store_true")
        p.add_argument(
            "--run-tag",
            default="",
            help="Optional suffix to avoid overwriting an earlier run today",
        )

    p_plan = sub.add_parser(
        "plan", help="Validate suite config and print execution plan (dry-run)"
    )
    _add_filter_args(p_plan)

    p_pre = sub.add_parser(
        "preflight", help="Check environment, datasets, and target configs"
    )
    _add_filter_args(p_pre)
    p_pre.add_argument(
        "--check-services",
        action="store_true",
        help="Also probe local Redis/Elasticsearch/Milvus/Embedding TCP ports",
    )

    p_run = sub.add_parser(
        "run", help="Execute daily evaluation targets and generate fixed reports"
    )
    _add_filter_args(p_run, default_date=_now_shanghai_stamp())
    p_run.add_argument("--fail-fast", action="store_true")
    p_run.add_argument(
        "--retry-failed",
        action="store_true",
        help="Competitor targets only: reuse target dir to retry failed/unscored questions (pass --run-tag <HHMMSS> to target a timestamped append-only dir; agent_memory requires canonical_retry.py or a fresh rerun)",
    )
    p_run.add_argument("--frozen-dir", type=Path, default=None)
    p_run.add_argument(
        "--no-auto-update",
        action="store_true",
        help="Skip pre-run repository update even when DAILY_AUTO_UPDATE=true (handled by daily.sh)",
    )
    p_run.add_argument(
        "--max-hours",
        type=float,
        default=None,
        help="Soft suite wall-clock limit in hours (0 = unlimited; defaults to DAILY_MAX_WALL_HOURS)",
    )
    p_run.add_argument(
        "--deadline-at",
        default=None,
        help="Daily wall-clock cutoff time HH:MM in suite timezone (e.g. 08:00; empty = disabled; defaults to DAILY_DEADLINE_AT)",
    )
    p_run.add_argument(
        "--target-max-hours",
        type=float,
        default=None,
        help="Optional per-target soft wall-clock limit in hours (0 = unlimited; defaults to DAILY_TARGET_MAX_WALL_HOURS)",
    )
    p_run.add_argument(
        "--keep-backend-data",
        action="store_true",
        default=None,
        help="When MINI8_BACKEND_MODE=ephemeral-docker, flush and retain <run_dir>/backend-data after container removal",
    )
    p_run.add_argument(
        "--sut-repo",
        default="",
        help="Optional Agent Memory git repository URL (official or fork HTTPS URL)",
    )
    p_run.add_argument(
        "--sut-branch",
        "--sut-ref",
        dest="sut_ref",
        default="",
        help="Optional Agent Memory branch, commit SHA, MR shorthand (!559/MR#559), or browser URL",
    )

    p_update = sub.add_parser(
        "update",
        help="Fetch latest mem_test_kit, agent-memory SUT (default mem2.0), and enabled competitor repos",
    )
    p_update.add_argument(
        "--suite-config",
        type=Path,
        default=Path(os.getenv("MINI8_SUITE_CONFIG", str(DEFAULT_SUITE))),
    )
    p_update.add_argument("--reports-root", type=Path, default=None)
    p_update.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect remote commits without modifying working trees or reinstalling venv",
    )
    p_update.add_argument(
        "--skip-kit", action="store_true", help="Skip updating mem_test_kit"
    )
    p_update.add_argument(
        "--skip-sut", action="store_true", help="Skip updating agent-memory SUT"
    )
    p_update.add_argument(
        "--skip-competitors",
        action="store_true",
        help="Skip updating enabled competitor repos",
    )
    p_update.add_argument(
        "--kit-branch", default=None, help="Override mem_test_kit branch"
    )
    p_update.add_argument(
        "--sut-branch",
        default=None,
        help="Override agent-memory branch (default: MINI8_SUT_BRANCH or mem2.0)",
    )
    p_update.add_argument(
        "--force-reinstall",
        action="store_true",
        help="Reinstall JiuwenMemory into venv even when the SUT commit SHA is unchanged",
    )
    p_update.add_argument(
        "--allow-stale-non-sut",
        action="store_true",
        help="Continue with clean local kit/competitor commits on transient remote fetch timeout (SUT and dirty trees still fail closed)",
    )

    p_rep = sub.add_parser(
        "report", help="Offline rebuild of fixed-format daily report(s)"
    )
    p_rep.add_argument(
        "--run-dir", type=Path, default=None, help="Single target run directory"
    )
    p_rep.add_argument(
        "--date-dir",
        type=Path,
        default=None,
        help="Date directory containing multiple target runs",
    )
    p_rep.add_argument("--frozen-dir", type=Path, default=None)
    p_rep.add_argument("--include", action="append", type=Path, default=[])

    p_trend = sub.add_parser(
        "trend",
        help="Aggregate all preserved historical daily reports into daily-trend.{json,md,html}",
    )
    p_trend.add_argument("--reports-root", type=Path, default=None)

    p_diff = sub.add_parser(
        "diff",
        help="Strict paired question-level diff and regression gate between two runs",
    )
    p_diff.add_argument(
        "--base",
        type=Path,
        required=True,
        help="Baseline run directory or daily_eval_report.json path",
    )
    p_diff.add_argument(
        "--head",
        type=Path,
        required=True,
        help="Candidate/head run directory or daily_eval_report.json path",
    )
    p_diff.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory to write daily-diff.{json,md,html}",
    )
    p_diff.add_argument("--cutoff", type=int, default=None)
    p_diff.add_argument(
        "--max-score-drop-pct",
        type=float,
        default=_env_nonneg_float("DAILY_REGRESSION_DROP_THRESHOLD_PCT", 2.0),
        help="Trigger regression gate when paired mean score drops more than this many percentage points",
    )
    p_diff.add_argument("--max-regressed-count", type=int, default=None)
    p_diff.add_argument("--max-root-cause-spike", type=int, default=None)
    p_diff.add_argument(
        "--max-retrieval-p95-increase-pct",
        type=float,
        default=None,
        help="Trigger latency gate when paired retrieval P95 increases beyond this percentage (requires n>=20 and >=50ms delta)",
    )
    p_diff.add_argument(
        "--max-add-turn-p95-increase-pct",
        type=float,
        default=None,
        help="Trigger latency gate when per-turn write P95 increases beyond this percentage (requires turns>=20 and >=50ms delta)",
    )
    p_diff.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Return exit code 4 when regression gate triggers",
    )
    p_diff.add_argument(
        "--notify",
        action="store_true",
        help="Send regression alert to DAILY_NOTIFY_WEBHOOK_URL when triggered",
    )

    p_sum = sub.add_parser(
        "summary",
        help="Build daily multi-subject comparison report (daily-summary.{json,md,html})",
    )
    p_sum.add_argument(
        "--date-dir",
        type=Path,
        default=None,
        help="Date directory containing subject daily_eval_report.json folders",
    )
    p_sum.add_argument(
        "--date",
        default=_today_shanghai(),
        help="Run date YYYY-MM-DD under reports root (used when --date-dir is omitted)",
    )
    p_sum.add_argument("--reports-root", type=Path, default=None)
    p_sum.add_argument(
        "--include-all-runs",
        action="store_true",
        help="Include all same-day historical/incomplete runs in main tables instead of folding them",
    )

    p_prune = sub.add_parser(
        "prune",
        help="Inspect or reclaim expired backend stores (Redis/ES/Milvus) and heavy runtime intermediates while preserving reports",
    )
    p_prune.add_argument(
        "--keep-days",
        type=int,
        default=7,
        help="Keep full runtime & backend stores for the most recent N days (default: 7)",
    )
    p_prune.add_argument(
        "--apply",
        action="store_true",
        help="Apply cleanup (without --apply, runs in read-only dry-run mode)",
    )
    p_prune.add_argument("--reports-root", type=Path, default=None)
    p_prune.add_argument(
        "--as-of",
        default=None,
        help="Override reference date YYYY-MM-DD (defaults to Asia/Shanghai today)",
    )
    p_prune.add_argument(
        "--skip-backend",
        action="store_true",
        help="Only prune heavy disk intermediates (preserves run_store.sqlite3 when backend stores exist)",
    )
    p_prune.add_argument(
        "--backend-only",
        action="store_true",
        help="Only delete expired Redis/ES/Milvus memory stores without deleting disk intermediates",
    )
    p_prune.add_argument(
        "--include-unreported",
        action="store_true",
        help="Also prune expired run directories that lack a complete valid daily_eval_report.{json,md,html} bundle",
    )

    args = parser.parse_args(argv)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    if args.command == "update":
        suite = load_suite_config(args.suite_config)
        reports_root = (args.reports_root or _default_reports_root()).resolve()
        try:
            result = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=not args.dry_run,
                update_kit=False if args.skip_kit else None,
                update_sut=False if args.skip_sut else None,
                update_competitors=False if args.skip_competitors else None,
                kit_branch=args.kit_branch,
                sut_branch=args.sut_branch,
                force_reinstall=args.force_reinstall,
                allow_stale_non_sut=args.allow_stale_non_sut,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        webhook_url = os.getenv("DAILY_NOTIFY_WEBHOOK_URL", "").strip()
        if webhook_url and not result["ok"]:
            result["notification"] = _notify_webhook(
                webhook_url,
                payload={
                    "event": "daily_update_failed",
                    "status": "failed",
                    "updated_at": result["updated_at"],
                    "warnings": result.get("warnings") or [],
                    "errors": result["errors"],
                },
            )
        elif webhook_url and result.get("warnings"):
            result["notification"] = _notify_webhook(
                webhook_url,
                payload={
                    "event": "daily_update_degraded",
                    "status": "degraded",
                    "updated_at": result["updated_at"],
                    "warnings": result["warnings"],
                },
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    if args.command == "prune":
        reports_root = (args.reports_root or _default_reports_root()).resolve()
        try:
            result = prune_reports_root(
                reports_root,
                keep_days=args.keep_days,
                apply=args.apply,
                as_of=args.as_of,
                skip_backend=args.skip_backend,
                backend_only=args.backend_only,
                include_unreported=args.include_unreported,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["errors"] else 0

    if args.command == "summary":
        if args.date_dir:
            target_date_dir = args.date_dir.resolve()
            resolved_date = target_date_dir.name
        else:
            reports_root = (args.reports_root or _default_reports_root()).resolve()
            exact_dir = (reports_root / args.date).resolve()
            if exact_dir.is_dir():
                target_date_dir = exact_dir
                resolved_date = args.date
            else:
                matches = sorted(
                    d
                    for d in (reports_root.iterdir() if reports_root.is_dir() else [])
                    if d.is_dir() and d.name.startswith(f"{args.date}_")
                )
                if matches:
                    target_date_dir = matches[-1].resolve()
                    resolved_date = target_date_dir.name
                else:
                    target_date_dir = exact_dir
                    resolved_date = args.date
        if not target_date_dir.is_dir():
            print(
                f"Error: date directory does not exist: {target_date_dir}",
                file=sys.stderr,
            )
            return 2
        summary_doc, paths = generate_daily_summary(
            target_date_dir,
            run_date=resolved_date,
            include_all_runs=args.include_all_runs,
        )
        print(
            json.dumps(
                {
                    "run_date": summary_doc["run_date"],
                    "total_subject_runs": summary_doc["total_subject_runs"],
                    "active_subject_runs": summary_doc["active_subject_runs"],
                    "archived_subject_runs": summary_doc["archived_subject_runs"],
                    "selection_group_count": summary_doc["selection_group_count"],
                    "paths": paths,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "trend":
        reports_root = (args.reports_root or _default_reports_root()).resolve()
        paths = write_daily_trend(reports_root)
        print(json.dumps(paths, ensure_ascii=False, indent=2))
        return 0

    if args.command == "diff":
        try:
            diff_doc = diff_runs(
                args.base,
                args.head,
                cutoff=args.cutoff,
                max_score_drop_pct=args.max_score_drop_pct,
                max_regressed_count=args.max_regressed_count,
                max_root_cause_spike=args.max_root_cause_spike,
                max_retrieval_p95_increase_pct=args.max_retrieval_p95_increase_pct,
                max_add_turn_p95_increase_pct=args.max_add_turn_p95_increase_pct,
            )
        except (OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        output: dict[str, Any] = {
            "paired_summary": diff_doc["paired_summary"],
            "regression_gate": diff_doc["regression_gate"],
        }
        diff_paths: dict[str, str] | None = None
        if args.out is not None:
            diff_paths = write_daily_diff(diff_doc, args.out)
            output["paths"] = diff_paths
        gate_triggered = not diff_doc["regression_gate"]["passed"]
        if args.notify and gate_triggered:
            webhook_url = os.getenv("DAILY_NOTIFY_WEBHOOK_URL", "").strip()
            if webhook_url:
                output["notification"] = _notify_webhook(
                    webhook_url,
                    payload=build_regression_webhook_payload(
                        diff_doc, diff_paths=diff_paths
                    ),
                )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        if args.fail_on_regression and gate_triggered:
            return 4
        return 0

    if args.command == "report":
        if args.run_dir:
            report, paths = generate_report_for_run(
                args.run_dir,
                include=args.include,
                frozen_dir=args.frozen_dir,
            )
            print(
                json.dumps(
                    {
                        "subject": report["1_test_subject"]["subject_name"],
                        "paths": paths,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.date_dir:
            summary = rebuild_reports_in_date_dir(
                args.date_dir, frozen_dir=args.frozen_dir
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        parser.error("report requires --run-dir or --date-dir")

    suite = load_suite_config(args.suite_config)
    reports_root = (args.reports_root or _default_reports_root()).resolve()

    if args.command == "plan":
        plan = build_execution_plan(
            suite,
            run_date=args.date,
            reports_root=reports_root,
            target_ids=tuple(args.target),
            subjects=tuple(args.subject),
            config_groups=tuple(args.config_group),
            include_disabled=args.include_disabled,
            run_tag=args.run_tag,
        )
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if args.command == "preflight":
        targets = suite.select_targets(
            target_ids=tuple(args.target),
            subjects=tuple(args.subject),
            config_groups=tuple(args.config_group),
            include_disabled=args.include_disabled,
        )
        result = run_preflight(suite, targets, check_services=args.check_services)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    if args.command == "run":
        if getattr(args, "sut_repo", "") or getattr(args, "sut_ref", ""):
            tpl_dir = str(HERE.parent / "template")
            if tpl_dir not in sys.path:
                sys.path.insert(0, tpl_dir)
            from evaluation.control.sut_source import resolve_sut_source

            bench_root = Path(
                os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")
            ).resolve()
            resolved_sut = resolve_sut_source(
                bench_root,
                args.sut_repo,
                args.sut_ref,
                materialize=True,
            )
            os.environ["MINI8_SUT"] = resolved_sut["checkout_dir"]
            os.environ["MINI8_SUT_REV"] = resolved_sut["commit"]
            os.environ["MINI8_SUT_REPO"] = resolved_sut["repo_url"]
            os.environ["MINI8_SUT_REF"] = resolved_sut["ref"]
            os.environ["MINI8_SUT_BRANCH_LABEL"] = resolved_sut["sut_branch"]
            os.environ["MINI8_SUT_MR"] = resolved_sut["sut_mr"]
            os.environ["MINI8_SUT_NON_PRIMARY"] = (
                "false" if resolved_sut["is_official_main"] else "true"
            )
        raw_keep = os.getenv("DAILY_PRUNE_KEEP_DAYS", "").strip()
        prune_keep_days: int | None = None
        if raw_keep:
            try:
                prune_keep_days = int(raw_keep)
            except ValueError:
                prune_keep_days = None
        code, summary = run_daily_suite(
            suite,
            run_date=args.date,
            reports_root=reports_root,
            target_ids=tuple(args.target),
            subjects=tuple(args.subject),
            config_groups=tuple(args.config_group),
            include_disabled=args.include_disabled,
            run_tag=args.run_tag,
            fail_fast=args.fail_fast,
            retry_failed=args.retry_failed,
            frozen_dir_override=args.frozen_dir,
            max_wall_hours=args.max_hours,
            deadline_at=args.deadline_at,
            target_max_wall_hours=args.target_max_hours,
            keep_backend_data=args.keep_backend_data,
            prune_keep_days=prune_keep_days,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return code

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
