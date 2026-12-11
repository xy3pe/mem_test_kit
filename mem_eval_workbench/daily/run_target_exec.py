"""Process-group time-boxed execution and status/report lifecycle for one target run."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, atomic_write_text
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.engine.launcher import CanonicalSourcePaths
from mem_eval_workbench.daily.response_transport import load_llm_api_keys
from mem_eval_workbench.daily.run_target_bootstrap import (
    commit_run_spec,
    configure_cache,
    ensure_embedding,
    ensure_storage_ready,
    write_immutable,
)
from mem_eval_workbench.daily.runtime_config import with_sut_pythonpath
from mem_eval_workbench.daily.suite_config import TargetConfig
from mem_eval_workbench.reporting.daily_report import generate_report_for_run


def build_source_paths(data_dir: Path, kit_dir: Path) -> CanonicalSourcePaths:
    """Discover available dataset source paths under ``data_dir`` and ``kit_dir``."""
    catalog_override = os.getenv("MINI8_DAILY_V1_CATALOG", "").strip()
    catalog_candidate = (
        Path(catalog_override).resolve()
        if catalog_override
        else (kit_dir / "datasets" / "daily-v1")
    )
    lme = data_dir / "longmemeval_s_cleaned.json"
    locomo_q = data_dir / "locomo/data/public/questions.jsonl"
    locomo_c = data_dir / "locomo/data/public/conversations.jsonl"
    persona = data_dir / "personamem"
    beam = data_dir / "beam/data/100K-00000-of-00001.parquet"
    return CanonicalSourcePaths(
        longmemeval_data=lme if lme.exists() else None,
        locomo_questions=locomo_q if locomo_q.exists() else None,
        locomo_conversations=locomo_c if locomo_c.exists() else None,
        personamem_root=persona if persona.exists() else None,
        beam_parquet=beam if beam.exists() else None,
        daily_v1_catalog_root=catalog_candidate if catalog_candidate.is_dir() else None,
    )


def terminate_process_group(
    proc: subprocess.Popen[Any],
    *,
    grace_seconds: float = 5.0,
    kill_wait_seconds: float = 2.0,
) -> None:
    """Terminate a child started with ``start_new_session=True`` along with all descendants."""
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
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=max(0.5, kill_wait_seconds))


def run_launcher_with_timebox(
    cmd: list[str],
    cwd: Path,
    *,
    hard_deadline_epoch: float | None = None,
    on_interrupt: Callable[[], None] | None = None,
) -> tuple[int, bool]:
    """Run launcher in its own process group so interrupts and time-boxes leave zero orphans."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=with_sut_pythonpath(os.environ),
        start_new_session=True,
    )
    prev_sigterm = None

    def _on_sigterm(_signum: int, _frame: object) -> None:
        if on_interrupt is not None:
            with suppress(Exception):
                on_interrupt()
        terminate_process_group(proc, grace_seconds=5.0, kill_wait_seconds=2.0)
        raise KeyboardInterrupt("Received SIGTERM")

    try:
        if signal.getsignal(signal.SIGTERM) is not None:
            prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    except ValueError:
        prev_sigterm = None

    time_boxed = False
    try:
        if hard_deadline_epoch is not None:
            remaining = max(0.0, hard_deadline_epoch - time.time())
            try:
                rc = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                time_boxed = True
                terminate_process_group(proc)
                rc = 3
        else:
            rc = proc.wait()
        if rc == 3:
            time_boxed = True
        return int(rc), time_boxed
    finally:
        if proc.poll() is None:
            terminate_process_group(proc)
        if prev_sigterm is not None:
            with suppress(ValueError):
                signal.signal(signal.SIGTERM, prev_sigterm)


def _write_run_status(
    out: Path,
    target: TargetConfig,
    sources: Mapping[str, Any],
    state: Mapping[str, Any],
) -> None:
    thinking_label = "开启" if target.llm.thinking_enabled else "关闭"
    cutoffs_label = ", ".join(f"Top {c}" for c in target.cutoffs)
    updated_at = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    lines = [
        f"# 每日评测运行记录 — {target.subject_name}（{target.config_group}）",
        "",
        f"开始时间  {state['started_at']}",
        f"运行状态  {state['state']}",
        (
            f"LLM 模型  {target.llm.model}（最大输出 Token：{target.llm.max_tokens}，"
            f"深度思考：{thinking_label}）"
        ),
        f"检索深度  {cutoffs_label}（主评 Top {target.primary_cutoff}）",
        "",
        "| 数据集 | 已选题数 | 历史数 |",
        "|---|---:|---:|",
        *[
            f"| {name} | {entry['query_count']} | {entry['history_count']} |"
            for name, entry in sorted(sources.items())
        ],
        "",
        *["- " + msg for msg in state["steps"]],
        "",
        state["note"],
        "",
        "更新时间  " + updated_at,
    ]
    atomic_write_text(out / "run-status.md", "\n".join(lines) + "\n", mode=0o644)
    atomic_write_json(
        out / "run-status.json",
        {
            "started_at": state["started_at"],
            "updated_at": updated_at,
            "state": state["state"],
            "completion_reason": state["completion_reason"],
            "time_limit_seconds": state["time_limit_seconds"],
            "note": state["note"],
        },
        mode=0o644,
    )


@dataclass(frozen=True)
class RunReportOptions:
    """Parameters governing report-wrapped execution of one target launcher."""

    run_spec_base: dict[str, Any]
    hard_deadline_epoch: float | None = None
    time_limit_seconds: float | None = None


def _classify_run_outcome(
    out: Path,
    *,
    sources: Mapping[str, Any],
    target: TargetConfig,
    outcome: Mapping[str, Any],
    state: dict[str, Any],
) -> int:
    launcher_rc = int(outcome["launcher_rc"])
    time_boxed = bool(outcome["time_boxed"])
    time_limit_seconds = outcome.get("time_limit_seconds")
    expected = sum(int(item["query_count"]) for item in sources.values())
    expected_cutoffs = expected * len(target.cutoffs)
    report_path = out / "report.json"
    if time_boxed:
        limit_note = f"（上限 {time_limit_seconds / 3600.0:.2f}h）" if time_limit_seconds else ""
        state.update(
            state="time_boxed",
            completion_reason="time_boxed",
            note=(
                f"已达时限提前优雅收尾{limit_note}，已完成题项报告见 "
                "[daily_eval_report.html](daily_eval_report.html) / "
                "[daily_eval_report.md](daily_eval_report.md)。"
            ),
        )
        return 3
    if report_path.is_file():
        native_report = json.loads(report_path.read_text(encoding="utf-8"))
        complete = (
            (out / "EXPERIMENT_COMPLETE").is_file()
            and native_report["query_count"] == expected
            and set(native_report["source_ids"]) == set(sources)
            and native_report["query_cutoff_count"] == expected_cutoffs
            and native_report["status_counts"] == {"succeeded": expected_cutoffs}
        )
        if complete:
            state.update(
                state="completed",
                completion_reason="completed",
                note=(
                    "完整评测报告见 [daily_eval_report.html](daily_eval_report.html) / "
                    "[daily_eval_report.md](daily_eval_report.md)。"
                ),
            )
            return 0
        state.update(
            state="completed_with_errors",
            completion_reason="completed_with_errors",
            note=(
                "评测已结束，存在失败或未完成题项，详见 "
                "[daily_eval_report.md](daily_eval_report.md)。"
            ),
        )
        return 1
    if not (out / "runtime/canonical-launcher.json").is_file():
        raise RuntimeError(f"Launcher did not finish (exit {launcher_rc})")
    return 1


def run_with_report(
    cmd: list[str],
    out: Path,
    manifest: dict[str, Any],
    target: TargetConfig,
    *,
    options: RunReportOptions | None = None,
    **kwargs: Any,
) -> int:
    """Run preflight checks, launch canonical scheduler, record status, and build daily report."""
    opts = options if options is not None else RunReportOptions(**kwargs)
    state: dict[str, Any] = {
        "started_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "steps": [],
        "state": "preflight",
        "note": "",
        "completion_reason": "running",
        "time_limit_seconds": opts.time_limit_seconds,
    }
    sources = manifest["sources"]

    def _record() -> None:
        _write_run_status(out, target, sources, state)

    with (out / ".daily-run.lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit("This experiment is already running") from exc
        exit_code = 1
        try:
            _record()
            ensure_storage_ready()
            state["steps"].append("Redis、Elasticsearch、Milvus 健康检查通过。")
            ensure_embedding(out, expected_dimensions=target.embedding.dimensions)
            state["steps"].append(f"Embedding ({target.embedding.model}) 探测通过。")
            _record()
            if not load_llm_api_keys():
                raise ValueError("Missing API_KEY / MINI8_PROVIDER_KEY / MINI8_PROVIDER_KEYS_FILE")
            embed_digest = configure_cache()
            state["steps"].append("LLM 与 Embedding SQLite 缓存已就绪。")
            write_immutable(
                out / "cache-deployment.json",
                {
                    "endpoint": target.llm.endpoint,
                    "model": target.llm.model,
                    "max_tokens": target.llm.max_tokens,
                    "thinking": "enabled" if target.llm.thinking_enabled else "disabled",
                    "embedding_digest": embed_digest,
                    "cache_dir": os.environ["MINI8_CACHE_DIR"],
                },
            )
            run_spec = json.loads(json.dumps(opts.run_spec_base))
            run_spec["config_group"]["embedding"]["digest"] = embed_digest
            run_spec["config_group"]["cache_policy"]["cache_dir"] = os.environ["MINI8_CACHE_DIR"]
            commit_run_spec(out / "run-spec.json", run_spec)

            state["state"] = "running"
            _record()

            def _mark_interrupted() -> None:
                state.update(
                    state="interrupted",
                    completion_reason="interrupted",
                    note="评测进程已中断；保留本次运行产物。",
                )
                _record()

            launcher_rc, time_boxed = run_launcher_with_timebox(
                cmd,
                out,
                hard_deadline_epoch=opts.hard_deadline_epoch,
                on_interrupt=_mark_interrupted,
            )
            exit_code = _classify_run_outcome(
                out,
                sources=sources,
                target=target,
                outcome={
                    "launcher_rc": launcher_rc,
                    "time_boxed": time_boxed,
                    "time_limit_seconds": opts.time_limit_seconds,
                },
                state=state,
            )
        except KeyboardInterrupt:
            state.update(
                state="interrupted",
                completion_reason="interrupted",
                note="评测进程已中断；保留本次运行产物。",
            )
            raise
        except SystemExit as exc:
            if exc.code not in (None, 0):
                preflight = state["state"] == "preflight"
                state.update(
                    state="blocked" if preflight else "failed",
                    completion_reason="blocked" if preflight else "failed",
                    note=str(exc.code) + ("（止于运行前检查）" if preflight else ""),
                )
            raise
        except Exception as exc:
            preflight = state["state"] == "preflight"
            state.update(
                state="blocked" if preflight else "failed",
                completion_reason="blocked" if preflight else "failed",
                note=str(exc) + ("（止于运行前检查）" if preflight else ""),
            )
            raise
        finally:
            _record()
            if (out / "artifacts/canonical/histories").is_dir():
                generate_report_for_run(out, subject_type="agent_memory")
        return exit_code


__all__ = [
    "build_source_paths",
    "run_launcher_with_timebox",
    "run_with_report",
    "terminate_process_group",
]
