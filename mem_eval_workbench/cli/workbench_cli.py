"""Thin CLI entrypoint for ``mem-workbench`` (FastAPI server & single-task worker)."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from mem_eval.common.errors import ConfigError, ExitCode, LockConflictError, MemEvalError
from mem_eval_workbench.server.app import create_app
from mem_eval_workbench.server.config import (
    WorkbenchConfig,
    default_kit_root,
    parse_public_origin,
)
from mem_eval_workbench.server.services.task_executor import execute_task


def _add_serve_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("serve", help="启动 FastAPI 评测工作台服务")
    p.add_argument("--host", default="127.0.0.1", help="监听主机（默认 127.0.0.1）")
    p.add_argument("--port", type=int, default=8744, help="监听端口（默认 8744）")
    p.add_argument(
        "--root",
        type=Path,
        default=default_kit_root() / "work" / "console-tasks",
        help="工作台任务与配置持久化目录",
    )
    p.add_argument(
        "--bench",
        type=Path,
        default=Path(os.environ.get("DAILY_BENCH_ROOT", "work/daily-bench")),
        help="bench 根目录",
    )
    p.add_argument("--daily-reports", type=Path, help="日评报告根目录（默认 <bench>/reports）")
    p.add_argument("--sut", type=Path, required=True, help="Agent Memory SUT 源码目录")
    p.add_argument("--kit-root", type=Path, default=default_kit_root(), help="mem_test_kit 根目录")
    p.add_argument("--ask-key", action="store_true", help="交互式无回显输入默认模型 API Key")
    p.add_argument("--credential-env", default="", help="读取默认 API Key 的环境变量名")
    p.add_argument(
        "--public-origin",
        default="",
        help="可信反向代理来源，例如 https://workbench.example.invalid",
    )
    p.add_argument("--max-concurrent", type=int, default=2, help="最大并发任务数（0 不限）")
    p.add_argument("--explorer-mcp-url", default="", help="可选本机回环 MCP Explorer 地址")
    p.add_argument("--allow-local-sut-repos", action="store_true", help="允许本地 Git 路径作为 SUT")
    p.add_argument("--no-scheduler", action="store_true", help="禁用内置每日定时调度线程")


def _add_worker_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("worker", help="执行单个已就绪的工作台任务目录")
    p.add_argument("--task-dir", type=Path, required=True, help="任务目录路径")
    p.add_argument("--bench", type=Path, required=True, help="bench 根目录")
    p.add_argument("--sut", type=Path, required=True, help="SUT 源码目录")
    p.add_argument("--kit-root", type=Path, default=default_kit_root(), help="mem_test_kit 根目录")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mem-workbench",
        description="Mem2 Evaluation Workbench FastAPI 服务与任务执行器",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    _add_serve_parser(sub)
    _add_worker_parser(sub)
    return parser


def _cmd_serve(ns: argparse.Namespace) -> int:
    if not 1 <= ns.port <= 65535:
        raise ConfigError("port 必须是 1 至 65535 的整数")
    if ns.public_origin:
        parse_public_origin(ns.public_origin)
    credential = ""
    if ns.ask_key:
        credential = getpass.getpass("Default provider key: ")
    elif ns.credential_env:
        credential = os.environ.get(ns.credential_env, "").strip()
    os.umask(0o077)
    cfg = WorkbenchConfig(
        bench=ns.bench.resolve(),
        sut=ns.sut.resolve(),
        root=ns.root.resolve(),
        daily_reports=ns.daily_reports.resolve() if ns.daily_reports else None,
        kit_root=ns.kit_root.resolve(),
        host=ns.host,
        port=ns.port,
        public_origin=ns.public_origin or None,
        max_concurrent=max(0, int(ns.max_concurrent)),
        credential=credential,
        credential_env=ns.credential_env,
        explorer_mcp_url=ns.explorer_mcp_url,
        allow_local_sut=bool(ns.allow_local_sut_repos),
        enable_scheduler=not bool(ns.no_scheduler),
        allow_test_host=False,
    )
    app = create_app(cfg)
    import uvicorn

    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")
    return int(ExitCode.OK)


def _cmd_worker(ns: argparse.Namespace) -> int:
    return int(
        execute_task(
            ns.task_dir.resolve(),
            kit=ns.kit_root.resolve(),
            bench=ns.bench.resolve(),
            sut=ns.sut.resolve(),
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Parse ``mem-workbench`` arguments and start either the server or a single worker."""
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.CONFIG_ERROR)
    try:
        if ns.action == "serve":
            return _cmd_serve(ns)
        return _cmd_worker(ns)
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
