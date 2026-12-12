"""Build the process environment and command for a frozen daily launch."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mem_eval_workbench.server.services.daily_trigger_service import DailyRunLaunchContext

from mem_eval_workbench.daily.routine_origin import (
    SOURCE_PROFILE_SUITE,
)
from mem_eval_workbench.daily.runtime_config import (
    load_bench_local_env,
    merge_local_env_defaults,
)
from mem_eval_workbench.server.services import (
    ops_service,
)
from mem_eval_workbench.server.services.profile_store import load_local_env_values


def _resolve_alert_root(context: DailyRunLaunchContext, reports_root: Path) -> Path | None:
    if context.task_root is not None:
        return context.task_root
    bench_path = Path(context.bench).resolve()
    candidates = (
        bench_path / "console-tasks",
        bench_path / "tasks",
        reports_root.parent / "console-tasks",
        reports_root.parent / "tasks",
        bench_path.parent / "console-tasks",
        bench_path.parent / "tasks",
    )
    for cand in candidates:
        if (cand / ops_service.ALERT_POLICY_FILE).is_file():
            return cand
    return None


def build_daily_cli_cmd(
    *,
    root: Path,
    batch_id: str,
    context: DailyRunLaunchContext,
    payload: Mapping[str, Any],
    sut_fields: tuple[str, str, str],
) -> list[str]:
    repo_url, ref, sut_mr = sut_fields
    cmd = [
        sys.executable,
        "-m",
        "mem_eval_workbench.cli.daily_cli",
        "run",
        "--reports-root",
        str(root),
        "--date",
        batch_id,
        "--bench",
        str(Path(context.bench).resolve()),
        "--sut",
        str(Path(context.sut).resolve()),
    ]
    suite_cfg = context.suite_config or payload.get("suite_config")
    if suite_cfg:
        cmd.extend(["--suite-config", str(Path(suite_cfg).resolve())])
    targets = payload.get("targets") or []
    if targets:
        cmd.extend(["--targets", ",".join(str(t) for t in targets)])
    deadline_at = str(payload.get("deadline_at") or context.deadline_at or "").strip()
    if deadline_at:
        cmd.extend(["--deadline-at", deadline_at])
    preset = str(payload.get("sampling_preset") or "").strip()
    if preset and preset not in {"from_config", "custom", "targeted"} and not suite_cfg:
        cmd.extend(["--sampling-preset", preset])
    if repo_url:
        cmd.extend(["--sut-repo", repo_url])
    if sut_mr:
        cmd.extend(["--sut-mr", sut_mr])
    elif ref:
        cmd.extend(["--sut-ref", ref])
    if payload.get("update_kit") is False or context.trigger_source == SOURCE_PROFILE_SUITE:
        cmd.append("--no-auto-update")
    if context.allow_local_sut:
        cmd.append("--allow-local-sut")
    return cmd


def build_daily_spawn_env(
    context: DailyRunLaunchContext,
    reports_root: Path,
    *,
    deadline_at: str | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    alert_root = _resolve_alert_root(context, reports_root)
    env.update(ops_service.alert_env_overrides(alert_root))
    if context.credential:
        env.setdefault("API_KEY", context.credential)
        env.setdefault("MINI8_PROVIDER_KEY", context.credential)
        env.setdefault("JUDGE_API_KEY", context.credential)
    disable_pool = bool((context.extra_env or {}).get("MINI8_DISABLE_KEY_POOL") == "1")
    if context.extra_env:
        if disable_pool and context.extra_env.get("API_KEY"):
            env.pop("MINI8_PROVIDER_KEYS", None)
            env.pop("MINI8_PROVIDER_KEYS_FILE", None)
        env.update(context.extra_env)
    if deadline_at == "":
        env["DAILY_DEADLINE_AT"] = ""
    bench_local = load_bench_local_env(context.bench, base_env=env)
    env.update(merge_local_env_defaults(env, bench_local))
    if not disable_pool:
        env.pop("MINI8_DISABLE_KEY_POOL", None)
        local_vals = load_local_env_values(kit=context.kit, bench=context.bench, base_env=env)
        for key_var in ("MINI8_PROVIDER_KEYS_FILE", "MINI8_PROVIDER_KEYS"):
            if not env.get(key_var) and local_vals.get(key_var):
                env[key_var] = local_vals[key_var]
    if context.allow_local_sut:
        env["MINI8_ALLOW_LOCAL_SUT"] = "1"
    return env
