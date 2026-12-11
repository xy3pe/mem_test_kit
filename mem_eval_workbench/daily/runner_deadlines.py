"""Wall-clock deadline resolution and process-group subprocess execution helpers."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.run_target_exec import terminate_process_group

_CLOCK_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
ExecutorFn = Callable[[Sequence[str], Path, dict[str, str]], int]


@dataclass(frozen=True)
class DeadlineConfig:
    """Inputs for resolving suite and per-target wall-clock time-boxes."""

    suite_timezone: str = "Asia/Shanghai"
    max_wall_hours: float | None = None
    deadline_at: str | None = None
    target_max_wall_hours: float | None = None
    timebox_grace_seconds: float | None = None


@dataclass(frozen=True)
class DeadlineWindow:
    """Resolved soft/hard wall-clock deadlines for a suite execution."""

    hard_deadline: float | None
    soft_deadline: float | None
    time_limit_seconds: float | None
    effective_max_hours: float
    effective_grace: float
    target_time_limit_seconds: float | None


def resolve_deadline_at_epoch(
    deadline_at: str,
    *,
    now_epoch: float,
    tz: ZoneInfo = SHANGHAI_TZ,
) -> float:
    """Resolve the next occurrence of a daily wall-clock ``HH:MM`` cutoff in ``tz``."""
    raw = str(deadline_at or "").strip()
    match = _CLOCK_HHMM_RE.fullmatch(raw)
    if not match:
        raise ValueError(
            f"Invalid DAILY_DEADLINE_AT / --deadline-at value {deadline_at!r}; "
            "expected HH:MM (00:00..23:59)"
        )
    hour, minute = int(match.group(1)), int(match.group(2))
    now_dt = datetime.fromtimestamp(now_epoch, tz=tz)
    target_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target_dt <= now_dt:
        target_dt = target_dt + timedelta(days=1)
    return target_dt.timestamp()


def resolve_suite_deadlines(config: DeadlineConfig, *, now_epoch: float) -> DeadlineWindow:
    """Compute effective suite-level soft and hard wall-clock deadlines."""
    effective_max_hours = (
        float(config.max_wall_hours)
        if config.max_wall_hours is not None
        else float(os.getenv("DAILY_MAX_WALL_HOURS", "0") or "0")
    )
    effective_deadline_at = (
        str(config.deadline_at).strip()
        if config.deadline_at is not None
        else os.getenv("DAILY_DEADLINE_AT", "").strip()
    )
    effective_target_max_hours = (
        float(config.target_max_wall_hours)
        if config.target_max_wall_hours is not None
        else float(os.getenv("DAILY_TARGET_MAX_WALL_HOURS", "0") or "0")
    )
    effective_grace = (
        float(config.timebox_grace_seconds)
        if config.timebox_grace_seconds is not None
        else float(os.getenv("DAILY_TIMEBOX_GRACE_SECONDS", "300") or "300")
    )
    target_limit = effective_target_max_hours * 3600.0 if effective_target_max_hours > 0 else None
    suite_tz = ZoneInfo(config.suite_timezone) if config.suite_timezone else SHANGHAI_TZ
    max_hours_dl = now_epoch + effective_max_hours * 3600.0 if effective_max_hours > 0 else None
    clock_dl = (
        resolve_deadline_at_epoch(effective_deadline_at, now_epoch=now_epoch, tz=suite_tz)
        if effective_deadline_at
        else None
    )
    candidates = [dl for dl in (max_hours_dl, clock_dl) if dl is not None]
    hard_dl = min(candidates) if candidates else None
    limit_sec = max(0.0, hard_dl - now_epoch) if hard_dl is not None else None
    soft_dl = (
        max(now_epoch, hard_dl - min(max(0.0, effective_grace), limit_sec * 0.5))
        if hard_dl is not None and limit_sec is not None
        else None
    )
    return DeadlineWindow(
        hard_deadline=hard_dl,
        soft_deadline=soft_dl,
        time_limit_seconds=limit_sec,
        effective_max_hours=effective_max_hours,
        effective_grace=effective_grace,
        target_time_limit_seconds=target_limit,
    )


def compute_target_deadlines(
    window: DeadlineWindow,
    target_started_epoch: float,
) -> tuple[float | None, float | None, float | None]:
    """Return ``(soft_deadline, hard_deadline, time_limit_seconds)`` for one target."""
    hard = window.hard_deadline
    limit = window.time_limit_seconds
    if window.target_time_limit_seconds is not None:
        per_target_hard = target_started_epoch + window.target_time_limit_seconds
        if hard is None or per_target_hard < hard:
            hard = per_target_hard
            limit = window.target_time_limit_seconds
    soft = (
        max(
            target_started_epoch,
            hard
            - min(
                max(0.0, window.effective_grace),
                max(0.0, hard - target_started_epoch) * 0.5,
            ),
        )
        if hard is not None
        else None
    )
    return soft, hard, limit


def default_subprocess_exec(cmd: Sequence[str], cwd: Path, env: dict[str, str]) -> int:
    """Execute one target subprocess in its own process group with optional hard deadline."""
    hard_raw = env.get("_MINI8_SUBPROCESS_HARD_DEADLINE", "").strip()
    hard_deadline = float(hard_raw) if hard_raw else None
    child_env = {k: v for k, v in env.items() if k != "_MINI8_SUBPROCESS_HARD_DEADLINE"}
    proc = subprocess.Popen(list(cmd), cwd=str(cwd), env=child_env, start_new_session=True)
    prev_sigterm = None

    def _on_sigterm(_signum: int, _frame: object) -> None:
        terminate_process_group(proc, grace_seconds=15.0)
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
                terminate_process_group(proc, grace_seconds=15.0)
                return 3
        return int(proc.wait())
    finally:
        if proc.poll() is None:
            terminate_process_group(proc, grace_seconds=15.0)
        if prev_sigterm is not None:
            with suppress(ValueError):
                signal.signal(signal.SIGTERM, prev_sigterm)


__all__ = [
    "DeadlineConfig",
    "DeadlineWindow",
    "ExecutorFn",
    "compute_target_deadlines",
    "default_subprocess_exec",
    "resolve_deadline_at_epoch",
    "resolve_suite_deadlines",
]
