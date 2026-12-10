"""Thin CLI entrypoint for ``mem-daily`` dispatching to daily runner and reporting."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from mem_eval.common.errors import ConfigError, ExitCode, LockConflictError, MemEvalError
from mem_eval_workbench.reporting.diff import DiffOptions, write_daily_diff
from mem_eval_workbench.reporting.summary import generate_daily_summary
from mem_eval_workbench.reporting.trend import write_daily_trend


def _add_run_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("run", help="执行每日评测套件批次")
    p.add_argument("--suite-config", type=Path, help="daily_suite.yml 路径")
    p.add_argument("--reports-root", type=Path, required=True, help="日评报告根目录")
    p.add_argument("--bench", type=Path, required=True, help="bench 根目录")
    p.add_argument("--sut", type=Path, required=True, help="Agent Memory SUT 源码目录")
    p.add_argument("--date", default="", help="批次日期/ID（默认当日）")
    p.add_argument("--targets", default="", help="逗号分隔的目标 ID 列表")
    p.add_argument("--deadline-at", default="", help="优雅截止时间 HH:MM")


def _add_target_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("target", help="执行单个日评目标")
    p.add_argument("--suite-config", type=Path, required=True, help="suite YAML 路径")
    p.add_argument("--target-id", required=True, help="目标 ID")
    p.add_argument("--run-dir", type=Path, required=True, help="输出目录")
    p.add_argument("--bench", type=Path, required=True, help="bench 根目录")
    p.add_argument("--sut", type=Path, required=True, help="SUT 源码目录")


def _add_prune_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("prune", help="预览或清理超期重型中间产物")
    p.add_argument("--reports-root", type=Path, required=True, help="日评报告根目录")
    p.add_argument("--keep-days", type=int, default=7, help="保留最近天数（1-365）")
    p.add_argument("--apply", action="store_true", help="真正执行删除（默认为 dry-run）")
    p.add_argument("--skip-backend", action="store_true", help="跳过在线后端清理")


def _add_update_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("update", help="更新 kit / SUT / 竞品仓库")
    p.add_argument("--bench", type=Path, required=True, help="bench 根目录")
    p.add_argument("--kit", type=Path, help="mem_test_kit 仓库路径")
    p.add_argument("--sut", type=Path, help="SUT 仓库路径")


def _add_reporting_subparsers(sub: argparse._SubParsersAction) -> None:
    diff_p = sub.add_parser("diff", help="生成两份日评报告的同题差异报告")
    diff_p.add_argument("--base", type=Path, required=True, help="基线报告目录")
    diff_p.add_argument("--head", type=Path, required=True, help="对照报告目录")
    diff_p.add_argument("--out", type=Path, required=True, help="输出目录")
    diff_p.add_argument("--cutoff", type=int, default=None, help="指定 Top-K cutoff")

    sum_p = sub.add_parser("summary", help="生成单日批次汇总对比报告")
    sum_p.add_argument("--date-dir", type=Path, required=True, help="日期报告目录")

    trend_p = sub.add_parser("trend", help="生成跨天趋势看板（HTML/JSON/MD）")
    trend_p.add_argument("--reports-root", type=Path, required=True, help="日评报告根目录")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mem-daily",
        description="Mem2 每日例行评测与报告生成命令行工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_run_subparser(sub)
    _add_target_subparser(sub)
    _add_prune_subparser(sub)
    _add_update_subparser(sub)
    _add_reporting_subparsers(sub)
    return parser


def _cmd_run(ns: argparse.Namespace) -> int:
    from mem_eval.common.timefmt import now_shanghai
    from mem_eval_workbench.daily.runner import DailyRunOptions, run_daily_suite
    from mem_eval_workbench.daily.suite_config import load_suite_config

    suite = load_suite_config(ns.suite_config.resolve() if ns.suite_config else None)
    targets = tuple(t.strip() for t in ns.targets.split(",") if t.strip()) if ns.targets else ()
    run_date = str(ns.date or now_shanghai().strftime("%Y-%m-%d"))
    opts = DailyRunOptions(
        run_date=run_date,
        reports_root=ns.reports_root.resolve(),
        target_ids=targets,
        deadline_at=ns.deadline_at or None,
    )
    rc, _summary = run_daily_suite(suite, options=opts)
    return int(rc)


def _cmd_target(ns: argparse.Namespace) -> int:
    from mem_eval_workbench.daily.run_target import run_target

    return int(
        run_target(
            ns.run_dir.resolve(),
            suite_config=ns.suite_config.resolve(),
            target_id=ns.target_id,
        )
    )


def _cmd_prune(ns: argparse.Namespace) -> int:
    if not 1 <= ns.keep_days <= 365:
        raise ConfigError("keep_days 必须是 1 至 365 的整数")
    from mem_eval_workbench.daily.retention import prune_reports_root

    result = prune_reports_root(
        ns.reports_root.resolve(),
        keep_days=ns.keep_days,
        apply=bool(ns.apply),
        skip_backend=bool(ns.skip_backend),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(ExitCode.OK)


def _cmd_update(ns: argparse.Namespace) -> int:
    from mem_eval_workbench.daily.suite_config import load_suite_config
    from mem_eval_workbench.daily.updater import run_daily_update

    suite = load_suite_config()
    result = run_daily_update(
        suite=suite,
        reports_root=ns.bench.resolve() / "reports",
        kit_dir=ns.kit.resolve() if ns.kit else None,
        sut_dir=ns.sut.resolve() if ns.sut else None,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(ExitCode.OK)


def _cmd_reporting(ns: argparse.Namespace) -> int:
    if ns.command == "diff":
        from mem_eval_workbench.reporting.diff import diff_runs

        diff_doc = diff_runs(
            ns.base.resolve(),
            ns.head.resolve(),
            options=DiffOptions(cutoff=ns.cutoff),
        )
        write_daily_diff(diff_doc, ns.out.resolve())
        return int(ExitCode.OK)
    if ns.command == "summary":
        generate_daily_summary(ns.date_dir.resolve())
        return int(ExitCode.OK)
    from mem_eval_workbench.reporting.trend import build_daily_trend

    reports_root = ns.reports_root.resolve()
    write_daily_trend(build_daily_trend(reports_root), reports_root)
    return int(ExitCode.OK)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse ``mem-daily`` arguments and execute the selected subcommand."""
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.CONFIG_ERROR)
    try:
        if ns.command == "run":
            return _cmd_run(ns)
        if ns.command == "target":
            return _cmd_target(ns)
        if ns.command == "prune":
            return _cmd_prune(ns)
        if ns.command == "update":
            return _cmd_update(ns)
        return _cmd_reporting(ns)
    except LockConflictError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(ExitCode.LOCK_CONFLICT)
    except (ConfigError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(ExitCode.CONFIG_ERROR)
    except MemEvalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(exc.exit_code)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(ExitCode.RUNTIME_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
