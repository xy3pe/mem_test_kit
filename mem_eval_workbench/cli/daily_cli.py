"""Thin CLI entrypoint for ``mem-daily`` dispatching to daily runner and reporting."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from mem_eval.common.errors import ConfigError, ExitCode, LockConflictError, MemEvalError
from mem_eval_workbench.reporting.diff import DiffOptions, write_daily_diff
from mem_eval_workbench.reporting.summary import generate_daily_summary
from mem_eval_workbench.reporting.trend import write_daily_trend

_SAMPLING_PRESET_FILES: dict[str, str] = {
    "daily_422": "configs/sampling/multi_dataset_sampling.daily-422.yml",
    "extended": "configs/sampling/multi_dataset_sampling.daily-422.yml",
    "smoke_8": "configs/sampling/sampling.yml",
    "mini": "configs/sampling/sampling.yml",
    "daily": "configs/sampling/multi_dataset_sampling.daily.yml",
    "one": "configs/sampling/multi_dataset_sampling.console-one.yml",
    "full": "configs/sampling/multi_dataset_sampling.daily-444.yml",
}


def _add_run_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("run", help="执行每日评测套件批次")
    p.add_argument("--suite-config", type=Path, help="daily_suite.yml 路径")
    p.add_argument("--reports-root", type=Path, default=None, help="日评报告根目录")
    p.add_argument("--bench", type=Path, default=None, help="bench 根目录")
    p.add_argument("--sut", type=Path, default=None, help="Agent Memory SUT 源码目录")
    p.add_argument("--date", default="", help="批次日期/ID（默认当日）")
    p.add_argument("--targets", default="", help="逗号分隔的目标 ID 列表")
    p.add_argument("--deadline-at", default="", help="优雅截止时间 HH:MM")
    p.add_argument("--sampling-config", type=Path, default=None, help="采样配置 YAML 路径")
    p.add_argument("--sampling-preset", default="", help="采样档位（daily_422 / smoke_8 等）")
    p.add_argument("--no-auto-update", action="store_true", help="跳过仓库自动更新")
    p.add_argument("--sut-repo", default="", help="自定义 SUT 代码仓库 URL")
    p.add_argument("--sut-ref", default="", help="自定义 SUT 分支或 Commit")
    p.add_argument("--sut-mr", default="", help="自定义 SUT MR/PR 编号")
    p.add_argument("--allow-local-sut", action="store_true", help="允许本地 SUT 仓库路径")


def _add_target_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("target", help="执行单个日评目标")
    p.add_argument("--suite-config", type=Path, required=True, help="suite YAML 路径")
    p.add_argument("--target-id", required=True, help="目标 ID")
    p.add_argument("--run-dir", type=Path, required=True, help="输出目录")
    p.add_argument("--bench", type=Path, default=None, help="bench 根目录")
    p.add_argument("--sut", type=Path, default=None, help="SUT 源码目录")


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
        description="Mem Eval 每日例行评测与报告生成命令行工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_run_subparser(sub)
    _add_target_subparser(sub)
    _add_prune_subparser(sub)
    _add_update_subparser(sub)
    _add_reporting_subparsers(sub)
    return parser


def _resolve_runtime_paths(
    bench_arg: Path | None,
    sut_arg: Path | None,
    reports_arg: Path | None = None,
) -> tuple[Path, Path, Path, Path]:
    from mem_eval_workbench.daily.suite_config import REPO_ROOT

    kit_root = Path(os.environ.get("MINI8_KIT") or REPO_ROOT).resolve()
    env_bench = os.environ.get("DAILY_BENCH_ROOT", "").strip()
    env_reports = os.environ.get("MINI8_REPORTS_ROOT", "").strip()
    env_sut = os.environ.get("MINI8_SUT", "").strip()

    reports_root = (
        reports_arg.resolve()
        if reports_arg is not None
        else (Path(env_reports).resolve() if env_reports else None)
    )
    if bench_arg is not None:
        bench_root = bench_arg.resolve()
    elif env_bench:
        bench_root = Path(env_bench).resolve()
    elif reports_root is not None:
        bench_root = reports_root.parent.resolve()
    else:
        raise ConfigError("需要提供 --bench 或设置环境变量 DAILY_BENCH_ROOT")

    if reports_root is None:
        reports_root = (bench_root / "reports").resolve()
    if sut_arg is not None:
        sut_root = sut_arg.resolve()
    elif env_sut:
        sut_root = Path(env_sut).resolve()
    else:
        sut_root = (bench_root / "env" / "sut").resolve()
    return kit_root, bench_root, sut_root, reports_root


def _export_daily_env(
    kit_root: Path,
    bench_root: Path,
    sut_root: Path,
    reports_root: Path,
) -> None:
    os.environ["MINI8_KIT"] = str(kit_root)
    os.environ["DAILY_BENCH_ROOT"] = str(bench_root)
    os.environ["MINI8_SUT"] = str(sut_root)
    os.environ["MINI8_REPORTS_ROOT"] = str(reports_root)
    os.environ.setdefault("MINI8_DATA", str((bench_root / "datasets").resolve()))
    os.environ.setdefault("MINI8_WORK", str((bench_root / "env").resolve()))
    os.environ.setdefault("MINI8_CACHE_DIR", str((bench_root / "cache").resolve()))


def _apply_sampling_override(ns: argparse.Namespace, kit_root: Path) -> None:
    if ns.sampling_config is not None:
        os.environ["MINI8_SAMPLING_CONFIG"] = str(ns.sampling_config.resolve())
        return
    preset = str(ns.sampling_preset or "").strip()
    if not preset or preset == "from_config":
        return
    rel = _SAMPLING_PRESET_FILES.get(preset)
    if rel is None:
        raise ConfigError(f"不支持的采样档位: {preset}")
    os.environ["MINI8_SAMPLING_CONFIG"] = str((kit_root / rel).resolve())


def _apply_sut_source_override(
    ns: argparse.Namespace,
    bench_root: Path,
    sut_root: Path,
) -> None:
    repo = str(ns.sut_repo or "").strip()
    ref = str(ns.sut_ref or "").strip()
    mr = str(ns.sut_mr or "").strip()
    if not (repo or ref or mr):
        return
    from mem_eval_workbench.daily.sut_source import (
        SutResolveOptions,
        is_official_default_source,
        prepare_sut_checkout,
    )

    effective_ref = (f"pr/{mr}" if mr.isdigit() else mr) if mr else ref
    if is_official_default_source(repo, effective_ref):
        if repo:
            os.environ["MINI8_SUT_REPO"] = repo
        if effective_ref:
            os.environ["MINI8_SUT_REF"] = effective_ref
        os.environ["MINI8_SUT_NON_PRIMARY"] = "false"
        return
    env_allow = os.getenv("MINI8_ALLOW_LOCAL_SUT", "").strip().lower() in {"1", "true", "yes"}
    allow_local = bool(ns.allow_local_sut) or env_allow
    resolved = prepare_sut_checkout(
        bench_root,
        repo_url=repo,
        ref=effective_ref,
        options=SutResolveOptions(
            allow_local=allow_local,
            materialize=True,
            base_sut=sut_root,
        ),
    )
    if resolved.get("checkout_dir"):
        os.environ["MINI8_SUT"] = str(Path(resolved["checkout_dir"]).resolve())
    if resolved.get("commit"):
        os.environ["MINI8_SUT_REV"] = str(resolved["commit"])
    os.environ["MINI8_SUT_REPO"] = str(resolved.get("repo_url") or "")
    os.environ["MINI8_SUT_REF"] = str(resolved.get("ref") or "")
    os.environ["MINI8_SUT_BRANCH_LABEL"] = str(resolved.get("sut_branch") or "")
    os.environ["MINI8_SUT_MR"] = str(resolved.get("sut_mr") or "")
    os.environ["MINI8_SUT_NON_PRIMARY"] = "false" if resolved.get("is_official_main") else "true"


def _cmd_run(ns: argparse.Namespace) -> int:
    from mem_eval.common.timefmt import now_shanghai
    from mem_eval_workbench.daily.runner import DailyRunOptions, run_daily_suite
    from mem_eval_workbench.daily.suite_config import load_suite_config

    kit_root, bench_root, sut_root, reports_root = _resolve_runtime_paths(
        ns.bench, ns.sut, ns.reports_root
    )
    _export_daily_env(kit_root, bench_root, sut_root, reports_root)
    if ns.no_auto_update:
        os.environ["DAILY_AUTO_UPDATE"] = "false"
    _apply_sampling_override(ns, kit_root)
    _apply_sut_source_override(ns, bench_root, sut_root)

    suite = load_suite_config(ns.suite_config.resolve() if ns.suite_config else None)
    targets = tuple(t.strip() for t in ns.targets.split(",") if t.strip()) if ns.targets else ()
    run_date = str(ns.date or now_shanghai().strftime("%Y-%m-%d"))
    opts = DailyRunOptions(
        run_date=run_date,
        reports_root=reports_root,
        target_ids=targets,
        deadline_at=ns.deadline_at or None,
    )
    rc, _summary = run_daily_suite(suite, options=opts)
    return int(rc)


def _cmd_target(ns: argparse.Namespace) -> int:
    from mem_eval_workbench.daily.run_target import run_target

    kit_root, bench_root, sut_root, reports_root = _resolve_runtime_paths(ns.bench, ns.sut)
    _export_daily_env(kit_root, bench_root, sut_root, reports_root)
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
