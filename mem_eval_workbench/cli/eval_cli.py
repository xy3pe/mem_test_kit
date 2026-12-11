"""Thin CLI entrypoint for ``mem-eval`` dispatching to mem_eval.engine workers."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from mem_eval.common.errors import ConfigError, ExitCode, LockConflictError, MemEvalError

_SUBCOMMANDS: dict[str, str] = {
    "ctl": "评测控制面操作（gateway/run/scheduler/campaign/doctor/finalize/memory-store）",
    "e2e": "端到端基准评测执行器（write -> recall -> LLM judge）",
    "ir": "离线组件级检索评测执行器（IR metrics）",
    "scheduler": "RunStore 调度工作进程",
    "cache-doctor": "SQLite LLM 响应缓存只读诊断与离线清理",
    "identity": "方法指纹与运行时身份计算工具",
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mem-eval",
        description="Mem2 Evaluation Kit 核心评测引擎命令行入口",
    )
    parser.add_argument(
        "command",
        choices=tuple(_SUBCOMMANDS.keys()),
        help="子命令：" + " | ".join(_SUBCOMMANDS.keys()),
    )
    parser.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="透传给目标子命令的参数（可使用 --help 查看详情）",
    )
    return parser


def _dispatch(command: str, rest: list[str]) -> int:
    if command == "ctl":
        from mem_eval.engine.workers.evalctl_commands import main as target_main
    elif command == "e2e":
        from mem_eval.engine.workers.e2e_runner import main as target_main
    elif command == "ir":
        from mem_eval.engine.workers.ir_runner import main as target_main
    elif command == "scheduler":
        from mem_eval.engine.workers.scheduler_worker import main as target_main
    elif command == "cache-doctor":
        from mem_eval.engine.cache_doctor import main as target_main
    elif command == "identity":
        from mem_eval.engine.identity.cli import main as target_main
    else:
        raise ConfigError(f"未知子命令: {command}")
    return int(target_main(rest))


def main(argv: Sequence[str] | None = None) -> int:
    """Parse top-level ``mem-eval`` command and dispatch with standard ExitCode mapping."""
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.CONFIG_ERROR)
    rest = list(ns.args)
    if rest and rest[0] == "--":
        rest = rest[1:]
    try:
        return _dispatch(ns.command, rest)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.RUNTIME_ERROR)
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
