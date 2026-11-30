"""Daily multi-subject evaluation orchestrator and report indexer."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from daily_report import REPORT_FILENAMES, generate_report_for_run
from suite_config import DailySuiteConfig, TargetConfig, load_suite_config

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SUITE = HERE / "daily_suite.yml"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _today_shanghai() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")


def _default_reports_root() -> Path:
    explicit = os.getenv("MINI8_REPORTS_ROOT", "").strip()
    if explicit:
        return Path(explicit).resolve()
    bench_root = Path(
        os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")
    )
    return (bench_root / "reports").resolve()


def _target_out_dir(date_dir: Path, target: TargetConfig, run_tag: str = "") -> Path:
    suffix = f"__{run_tag}" if run_tag else ""
    return date_dir / f"{target.run_dir_name}{suffix}"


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
) -> dict[str, Any]:
    json_path = out_dir / REPORT_FILENAMES[0]
    entry: dict[str, Any] = {
        "target_id": target_id,
        "output_dir": os.path.relpath(out_dir, date_dir),
        "status": status,
        "exit_code": exit_code,
        "elapsed_seconds": round(elapsed_seconds, 2)
        if elapsed_seconds is not None
        else None,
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
    return entry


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

    lines = [
        f"# 每日评测汇总索引 — {run_date}",
        "",
        f"> 生成时间：{payload['generated_at']} | 共 {payload['target_count']} 个测试对象配置组（成功 {payload['succeeded_targets']} / 失败 {payload['failed_targets']}）",
        "",
        "| 测试对象 | 配置组 | 状态 | 完成题数 | 总正确率 | LLM Token | Embedding Token | LLM 缓存命中率 | Embedding 缓存命中率 | 独立报告 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for e in entries:
        links = []
        if e.get("report_md"):
            links.append(f"[MD]({e['report_md']})")
        if e.get("report_html"):
            links.append(f"[HTML]({e['report_html']})")
        if e.get("report_json"):
            links.append(f"[JSON]({e['report_json']})")
        done = (
            f"{e.get('succeeded_questions', 0)}/{e.get('planned_questions', 0)}"
            if "planned_questions" in e
            else "—"
        )
        lines.append(
            "| "
            + " | ".join(
                [
                    str(e.get("subject_name") or e["target_id"]),
                    str(e.get("config_group") or "—"),
                    str(e["status"]),
                    done,
                    _fmt(e.get("overall_mean_score_percent"), "%"),
                    _fmt(e.get("llm_total_tokens")),
                    _fmt(e.get("embedding_total_tokens")),
                    _fmt(e.get("llm_cache_hit_rate_percent"), "%"),
                    _fmt(e.get("embedding_cache_hit_rate_percent"), "%"),
                    " · ".join(links) if links else "—",
                ]
            )
            + " |"
        )
    lines.append("")
    _atomic_write(md_path, "\n".join(lines))
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
    }


def _default_subprocess_exec(cmd: Sequence[str], cwd: Path, env: dict[str, str]) -> int:
    completed = subprocess.run(list(cmd), cwd=str(cwd), env=env, check=False)
    return int(completed.returncode)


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

    date_dir = (reports_root / run_date).resolve()
    date_dir.mkdir(parents=True, exist_ok=True)
    lock_path = date_dir / ".daily-suite.lock"

    with lock_path.open("a") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                f"Daily suite is already running for {run_date} ({lock_path})"
            )

        env = os.environ.copy()
        py = sys.executable
        frozen_dir = frozen_dir_override.resolve() if frozen_dir_override else None
        entries: list[dict[str, Any]] = []
        any_failed = False

        # Ensure competitors have a frozen canonical selection directory if no agent_memory run precedes them.
        has_competitor = any(t.subject_type == "competitor" for t in targets)
        first_agent = next(
            (t for t in targets if t.subject_type == "agent_memory"), None
        )
        if has_competitor and frozen_dir is None:
            if first_agent is not None:
                frozen_dir = _target_out_dir(date_dir, first_agent, run_tag=run_tag)
            else:
                # Prepare frozen canonical selection into date_dir/_frozen_selection
                frozen_dir = date_dir / "_frozen_selection"
                prep_target = next(
                    (t for t in suite.targets if t.subject_type == "agent_memory"), None
                )
                if prep_target is None:
                    raise RuntimeError(
                        "Cannot auto-prepare frozen canonical fixtures without an agent_memory target or --frozen-dir"
                    )
                if not (frozen_dir / "artifacts/canonical/queries").is_dir():
                    rc = executor(
                        [
                            py,
                            "-B",
                            str(HERE / "run.py"),
                            "prepare",
                            str(frozen_dir),
                            "--suite-config",
                            str(suite.config_path),
                            "--target",
                            prep_target.id,
                            "--run-date",
                            run_date,
                        ],
                        HERE,
                        env,
                    )
                    if rc != 0:
                        raise RuntimeError(
                            f"Failed to prepare shared frozen selection (exit {rc})"
                        )

        for target in targets:
            out_dir = _target_out_dir(date_dir, target, run_tag=run_tag)
            out_dir.mkdir(parents=True, exist_ok=True)
            started = time.perf_counter()
            rc = 1
            err_msg: str | None = None
            try:
                if target.subject_type == "agent_memory":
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
                        run_date,
                    ]
                    rc = executor(prep_cmd, HERE, env)
                    if rc == 0:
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
                            run_date,
                        ]
                        rc = executor(run_cmd, HERE, env)
                    if (
                        frozen_dir is None
                        and (out_dir / "artifacts/canonical/queries").is_dir()
                    ):
                        frozen_dir = out_dir
                else:
                    assert frozen_dir is not None
                    mem_cmd = [
                        py,
                        "-B",
                        str(HERE / "competitors/memory_run.py"),
                        "--suite-config",
                        str(suite.config_path),
                        "--target",
                        target.id,
                        "--frozen-dir",
                        str(frozen_dir),
                        "--out",
                        str(out_dir),
                        "--run-date",
                        run_date,
                    ]
                    rc = executor(mem_cmd, HERE, env)
                    if rc == 0:
                        score_cmd = [
                            py,
                            "-B",
                            str(HERE / "competitors/score.py"),
                            "--suite-config",
                            str(suite.config_path),
                            "--target",
                            target.id,
                            "--frozen-dir",
                            str(frozen_dir),
                            "--out",
                            str(out_dir),
                        ]
                        if retry_failed:
                            score_cmd.append("--retry-failed")
                        rc = executor(score_cmd, HERE, env)
            except Exception as exc:
                rc = 1
                err_msg = f"{type(exc).__name__}: {exc}"

            elapsed = time.perf_counter() - started
            status = "succeeded" if rc == 0 else "failed"
            if rc != 0:
                any_failed = True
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
            write_daily_index(date_dir, run_date=run_date, entries=entries)
            if rc != 0 and fail_fast:
                break

        index_paths = write_daily_index(date_dir, run_date=run_date, entries=entries)
        return (1 if any_failed else 0), {
            "run_date": run_date,
            "date_dir": str(date_dir),
            "index": index_paths,
            "entries": entries,
        }


def run_preflight(
    suite: DailySuiteConfig, targets: Sequence[TargetConfig]
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    api_key = os.getenv("API_KEY") or os.getenv("MINI8_PROVIDER_KEY") or ""
    _add(
        "provider_key",
        bool(api_key.strip()),
        "present" if api_key.strip() else "missing API_KEY / MINI8_PROVIDER_KEY",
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

    for target in targets:
        _add(
            f"sampling:{target.id}",
            target.sampling_config.is_file(),
            str(target.sampling_config),
        )

    if any(t.subject_type == "agent_memory" for t in targets):
        sut_raw = os.getenv("MINI8_SUT", "").strip()
        sut_dir = Path(sut_raw) if sut_raw else None
        _add(
            "sut_dir",
            bool(sut_dir and sut_dir.is_dir()),
            str(sut_dir) if sut_dir else "MINI8_SUT unset",
        )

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
    index_paths = write_daily_index(date_dir, run_date=date_dir.name, entries=entries)
    return {"date_dir": str(date_dir), "rebuilt": len(entries), "index": index_paths}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE)
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_filter_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--date",
            default=_today_shanghai(),
            help="Run date YYYY-MM-DD (Asia/Shanghai)",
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

    p_run = sub.add_parser(
        "run", help="Execute daily evaluation targets and generate fixed reports"
    )
    _add_filter_args(p_run)
    p_run.add_argument("--fail-fast", action="store_true")
    p_run.add_argument("--retry-failed", action="store_true")
    p_run.add_argument("--frozen-dir", type=Path, default=None)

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

    args = parser.parse_args(argv)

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
        result = run_preflight(suite, targets)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    if args.command == "run":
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
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return code

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
