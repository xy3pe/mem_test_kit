"""Fail-closed daily repository updater for mem_test_kit, agent-memory SUT, and competitors."""

from __future__ import annotations

import fcntl
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.suite_config import REPO_ROOT, SuiteConfig
from mem_eval_workbench.daily.updater_git import (
    RepoUpdateSpec,
    default_run_cmd,
    reinstall_sut_in_venv,
    update_detached_repo,
    update_kit_repo,
)

DEFAULT_SUT_REPO = "https://gitcode.com/openJiuwen/agent-memory.git"
DEFAULT_SUT_BRANCH = "mem2.0"


@dataclass(frozen=True)
class DailyUpdateOptions:
    """Configuration options controlling ``run_daily_update``."""

    update_kit: bool | None = None
    update_sut: bool | None = None
    update_competitors: bool | None = None
    kit_dir: str | Path | None = None
    sut_dir: str | Path | None = None
    work_dir: str | Path | None = None
    kit_branch: str | None = None
    sut_branch: str | None = None
    sut_repo_url: str | None = None
    force_reinstall: bool = False
    allow_stale_non_sut: bool = False
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None
    env: Mapping[str, str] | None = None


def _env_flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    raw = str(environ.get(name, "")).strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


def _update_competitor_targets(
    enabled_targets: Sequence[Any],
    *,
    ctx: Mapping[str, Any],
    summary: dict[str, Any],
) -> None:
    resolved_work: Path = ctx["resolved_work"]
    environ: Mapping[str, str] = ctx["environ"]
    apply: bool = ctx["apply"]
    exec_cmd = ctx["exec_cmd"]
    degrade_non_sut: bool = ctx["degrade_non_sut"]

    seen_dirs: set[Path] = set()
    for target in enabled_targets:
        if target.subject_type != "competitor":
            continue
        adapter_name = str(target.system_params.get("adapter") or target.subject_name).strip()
        repo_dir = (resolved_work / adapter_name).resolve()
        if repo_dir in seen_dirs:
            continue
        seen_dirs.add(repo_dir)
        branch_override = str(
            environ.get(f"DAILY_COMPETITOR_BRANCH_{target.subject_id.upper()}", "")
        ).strip()
        spec = RepoUpdateSpec(
            label=f"competitor:{adapter_name}",
            repo_url=target.repository,
            branch=branch_override,
            apply=apply,
            allow_stale_on_fetch_error=degrade_non_sut,
        )
        try:
            comp_res = update_detached_repo(repo_dir, spec, run_cmd=exec_cmd)
            comp_res["subject_id"] = target.subject_id
            comp_res["adapter"] = adapter_name
            summary["competitors"].append(comp_res)
            if comp_res.get("status") == "stale_fetch_failed":
                summary["warnings"].append(
                    f"competitor:{adapter_name}: {comp_res.get('warning')} "
                    f"(continuing with clean local commit {comp_res.get('old_sha', '')[:12]})"
                )
        except Exception as exc:  # noqa: BLE001
            summary["ok"] = False
            summary["errors"].append(f"competitor:{adapter_name}: {exc}")


def run_daily_update(
    *,
    suite: SuiteConfig,
    reports_root: str | Path,
    apply: bool = True,
    options: DailyUpdateOptions | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Update mem_test_kit, agent-memory SUT, and enabled competitor repos under global lock."""
    opts = options if options is not None else DailyUpdateOptions(**kwargs)
    exec_cmd = opts.run_cmd or default_run_cmd
    environ = opts.env if opts.env is not None else os.environ

    def _get(name: str, default: str = "") -> str:
        return str(environ.get(name, default)).strip()

    do_kit = (
        opts.update_kit
        if opts.update_kit is not None
        else _env_flag(environ, "DAILY_UPDATE_KIT", True)
    )
    do_sut = (
        opts.update_sut
        if opts.update_sut is not None
        else _env_flag(environ, "DAILY_UPDATE_SUT", True)
    )
    do_comp = (
        opts.update_competitors
        if opts.update_competitors is not None
        else _env_flag(environ, "DAILY_UPDATE_COMPETITORS", True)
    )
    degrade_non_sut = bool(opts.allow_stale_non_sut)

    root = Path(reports_root).resolve()
    bench_root = Path(_get("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench"))
    resolved_work = Path(opts.work_dir or _get("MINI8_WORK") or (bench_root / "env")).resolve()
    resolved_kit = Path(opts.kit_dir or _get("MINI8_KIT") or REPO_ROOT).resolve()
    resolved_sut = Path(opts.sut_dir or _get("MINI8_SUT") or (resolved_work / "sut")).resolve()
    resolved_kit_branch = (
        opts.kit_branch if opts.kit_branch is not None else _get("DAILY_KIT_BRANCH", "")
    )
    resolved_sut_branch = (
        opts.sut_branch
        if opts.sut_branch is not None
        else (_get("MINI8_SUT_BRANCH") or DEFAULT_SUT_BRANCH)
    )
    resolved_sut_url = (
        opts.sut_repo_url
        if opts.sut_repo_url is not None
        else (_get("MINI8_SUT_REPO") or DEFAULT_SUT_REPO)
    )

    summary: dict[str, Any] = {
        "schema_version": 1,
        "mode": "apply" if apply else "dry_run",
        "ok": True,
        "updated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "kit": None,
        "sut": None,
        "competitors": [],
        "warnings": [],
        "errors": [],
    }

    with ExitStack() as stack:
        if apply:
            root.mkdir(parents=True, exist_ok=True)
            lock_path = root / ".daily-suite.lock"
            lock_handle = stack.enter_context(lock_path.open("a", encoding="utf-8"))
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SystemExit(
                    f"Another daily suite run, prune, or update is already active ({lock_path})"
                ) from exc
        else:
            stack.enter_context(nullcontext())

        if do_kit:
            try:
                kit_res = update_kit_repo(
                    resolved_kit,
                    branch=resolved_kit_branch,
                    apply=apply,
                    run_cmd=exec_cmd,
                    allow_stale_on_fetch_error=degrade_non_sut,
                )
                summary["kit"] = kit_res
                if kit_res.get("status") == "stale_fetch_failed":
                    summary["warnings"].append(
                        f"kit: {kit_res.get('warning')} "
                        f"(continuing with clean local commit {kit_res.get('old_sha', '')[:12]})"
                    )
            except Exception as exc:  # noqa: BLE001
                summary["ok"] = False
                summary["errors"].append(f"kit: {exc}")

        enabled_targets = suite.select_targets(include_disabled=False)
        has_am = any(target.subject_type == "agent_memory" for target in enabled_targets)
        if do_sut and has_am:
            sut_spec = RepoUpdateSpec(
                label="agent-memory",
                repo_url=resolved_sut_url,
                branch=resolved_sut_branch,
                apply=apply,
            )
            try:
                sut_res = update_detached_repo(resolved_sut, sut_spec, run_cmd=exec_cmd)
                sut_res["venv_reinstalled"] = False
                if apply and (sut_res["updated"] or opts.force_reinstall):
                    venv_python = resolved_work / "venv" / "bin" / "python"
                    warning = reinstall_sut_in_venv(resolved_sut, venv_python, run_cmd=exec_cmd)
                    sut_res["venv_reinstalled"] = True
                    if warning:
                        sut_res["venv_reinstall_mode"] = "offline_no_deps_fallback"
                        sut_res["warning"] = warning
                        summary["warnings"].append(f"sut: {warning}")
                summary["sut"] = sut_res
            except Exception as exc:  # noqa: BLE001
                summary["ok"] = False
                summary["errors"].append(f"sut: {exc}")

        if do_comp:
            _update_competitor_targets(
                enabled_targets,
                ctx={
                    "resolved_work": resolved_work,
                    "environ": environ,
                    "apply": apply,
                    "exec_cmd": exec_cmd,
                    "degrade_non_sut": degrade_non_sut,
                },
                summary=summary,
            )

    return summary


update_repositories = run_daily_update

__all__ = [
    "DEFAULT_SUT_BRANCH",
    "DEFAULT_SUT_REPO",
    "DailyUpdateOptions",
    "run_daily_update",
    "update_repositories",
]
