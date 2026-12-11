"""Recurring daily evaluation schedule persistence, next-run calculation, and scheduler thread."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.server.config import DEFAULT_SUT_REF, DEFAULT_SUT_REPO

logger = logging.getLogger(__name__)

SCHEDULE_FILENAME = ".daily-schedule.json"
SCHEDULE_LOCK = ".daily-schedule.lock"
TIME_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

WEEKDAYS = range(5)
SATURDAY = (5,)
WEEKLY_TRIGGER_AT = "00:00"
WEEKLY_PRESET = "locomo_refined_full"

SAMPLING_PRESETS: tuple[dict[str, str], ...] = (
    {"id": "daily_1152", "label": "1152 题正式日评"},
    {"id": "daily_862", "label": "862 题旧版日评"},
    {"id": "daily_422", "label": "422 题旧版日评"},
    {"id": "smoke_8", "label": "8 题快速冒烟"},
)


def default_daily_schedule(
    *,
    available_targets: list[dict[str, Any]] | None = None,
    default_deadline: str = "08:00",
) -> dict[str, Any]:
    """Return the default disabled daily schedule configuration."""
    enabled_ids = [t["id"] for t in (available_targets or []) if t.get("enabled")]
    return {
        "schema_version": 1,
        "enabled": False,
        "trigger_at": "00:00",
        "deadline_at": default_deadline,
        "targets": enabled_ids,
        "sampling_preset": "daily_1152",
        "sut_mode": "branch",
        "sut_repo": DEFAULT_SUT_REPO,
        "sut_ref": DEFAULT_SUT_REF,
        "sut_mr": "",
        "update_kit": True,
        "update_competitors": True,
        "last_triggered_at": "",
        "last_status": "",
        "last_batch_id": "",
        "last_trigger_date": "",
        "last_triggered_date": "",
        "misfire_grace_minutes": 15,
    }


def _last_triggered_date(cfg: Mapping[str, Any]) -> str:
    return str(cfg.get("last_triggered_date") or cfg.get("last_trigger_date") or "").strip()


def _grace_minutes(cfg: Mapping[str, Any]) -> int:
    raw = cfg.get("misfire_grace_minutes", 15)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 15
    return max(1, min(int(raw), 120))


def detect_host_daily_cron() -> bool:
    """Return True if the current user's crontab contains a legacy daily.sh entry."""
    try:
        res = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if res.returncode != 0:
        return False
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        is_active_line = bool(line) and not line.startswith("#")
        if is_active_line and ("daily.sh" in line or "daily_runner" in line):
            return True
    return False


def compute_next_trigger(
    cfg: Mapping[str, Any],
    *,
    now_dt: datetime | None = None,
    weekdays: range | tuple[int, ...] = WEEKDAYS,
) -> str | None:
    """Compute the next Asia/Shanghai ISO trigger timestamp if enabled."""
    if not cfg.get("enabled"):
        return None
    raw_time = str(cfg.get("trigger_at") or "00:00").strip()
    if not TIME_HHMM_RE.fullmatch(raw_time):
        return None
    hour, minute = (int(part) for part in raw_time.split(":"))
    now = now_dt.astimezone(SHANGHAI_TZ) if now_dt else datetime.now(SHANGHAI_TZ)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    today_str = now.strftime("%Y-%m-%d")
    already_fired = _last_triggered_date(cfg) == today_str
    if candidate <= now or already_fired:
        candidate = candidate + timedelta(days=1)
    while candidate.weekday() not in weekdays:
        candidate += timedelta(days=1)
    return candidate.isoformat(timespec="seconds")


def _load_schedule_merged(
    reports_root: Path,
    *,
    available_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    base = default_daily_schedule(available_targets=available_targets)
    path = Path(reports_root) / SCHEDULE_FILENAME
    if path.is_file():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                base.update(saved)
        except (OSError, ValueError):
            pass
    return base


def _weekly_schedule(cfg: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **cfg.get("weekly_history", {}),
        "enabled": cfg["enabled"],
        "trigger_at": WEEKLY_TRIGGER_AT,
        "sampling_preset": WEEKLY_PRESET,
    }


def get_daily_schedule(
    reports_root: Path,
    *,
    available_targets: list[dict[str, Any]] | None = None,
    recent_sources: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Read schedule configuration enriched with computed next_trigger_at & metadata."""
    cfg = _load_schedule_merged(reports_root, available_targets=available_targets)
    cfg["next_trigger_at"] = compute_next_trigger(cfg)
    weekly = _weekly_schedule(cfg)
    weekly["next_trigger_at"] = compute_next_trigger(weekly, weekdays=SATURDAY)
    cfg["weekly"] = weekly
    cfg["host_cron_detected"] = detect_host_daily_cron()
    cfg["available_targets"] = available_targets or []
    cfg["sampling_presets"] = list(SAMPLING_PRESETS)
    cfg["recent_sources"] = recent_sources or []
    cfg["default_repo_url"] = DEFAULT_SUT_REPO
    cfg["default_ref"] = DEFAULT_SUT_REF
    cfg["default_deadline_at"] = "08:00"
    return cfg


def _validate_schedule_payload(
    payload: Mapping[str, Any],
    valid_target_ids: set[str],
) -> dict[str, Any]:
    enabled = payload.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    trigger_at = str(payload.get("trigger_at") or "00:00").strip()
    if not TIME_HHMM_RE.fullmatch(trigger_at):
        raise ValueError("trigger_at 必须是 HH:MM 格式（00:00-23:59）")
    deadline_at = str(payload.get("deadline_at") or "").strip()
    if deadline_at and not TIME_HHMM_RE.fullmatch(deadline_at):
        raise ValueError("deadline_at 必须为空或 HH:MM 格式")
    preset = str(payload.get("sampling_preset") or "daily_1152").strip()
    valid_presets = {item["id"] for item in SAMPLING_PRESETS}
    if preset not in valid_presets:
        raise ValueError(f"不支持的采样档位: {preset}")
    raw_targets = payload.get("targets")
    if not isinstance(raw_targets, list):
        raise ValueError("targets 必须是目标 ID 列表")
    targets = [str(t).strip() for t in raw_targets if isinstance(t, str) and t.strip()]
    if enabled and not targets:
        raise ValueError("启用每日定时调度时至少需要选择 1 个评测目标")
    if valid_target_ids:
        unknown = [t for t in targets if t not in valid_target_ids]
        if unknown:
            raise ValueError(f"未知的每日评测目标: {', '.join(unknown)}")
    sut_mode = str(payload.get("sut_mode") or "branch").strip()
    if sut_mode not in ("branch", "mr", "default"):
        raise ValueError("sut_mode 必须为 branch、mr 或 default")
    return {
        "enabled": enabled,
        "trigger_at": trigger_at,
        "deadline_at": deadline_at,
        "targets": list(dict.fromkeys(targets)),
        "sampling_preset": preset,
        "sut_mode": sut_mode,
        "sut_repo": str(payload.get("sut_repo") or DEFAULT_SUT_REPO).strip(),
        "sut_ref": str(payload.get("sut_ref") or DEFAULT_SUT_REF).strip(),
        "sut_mr": str(payload.get("sut_mr") or "").strip(),
        "update_kit": bool(payload.get("update_kit", True)),
        "update_competitors": bool(payload.get("update_competitors", True)),
    }


def save_daily_schedule(
    reports_root: Path,
    payload: Mapping[str, Any],
    *,
    available_targets: list[dict[str, Any]] | None = None,
    recent_sources: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Validate and atomically save the daily schedule configuration."""
    valid_ids = {t["id"] for t in (available_targets or []) if t.get("id")}
    validated = _validate_schedule_payload(payload, valid_ids)
    root = Path(reports_root)
    with file_lock(root / SCHEDULE_LOCK):
        current = _load_schedule_merged(root, available_targets=available_targets)
        current.update(validated)
        atomic_write_json(root / SCHEDULE_FILENAME, current)
    return get_daily_schedule(
        root,
        available_targets=available_targets,
        recent_sources=recent_sources,
    )


def sync_schedule_routine_targets(
    reports_root: Path,
    *,
    added_target_id: str | None = None,
    removed_target_id: str | None = None,
) -> None:
    """Keep saved daily schedule target selections synchronized with profile routine edits."""
    root = Path(reports_root)
    path = root / SCHEDULE_FILENAME
    if not path.is_file():
        return
    with file_lock(root / SCHEDULE_LOCK):
        current = _load_schedule_merged(root)
        targets = list(current.get("targets") or [])
        changed = False
        if added_target_id and added_target_id not in targets:
            targets.append(added_target_id)
            changed = True
        if removed_target_id and removed_target_id in targets:
            targets = [t for t in targets if t != removed_target_id]
            changed = True
        if changed:
            current["targets"] = targets
            atomic_write_json(path, current)


def check_and_run_scheduled_daily(
    reports_root: Path,
    *,
    trigger_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    now_dt: datetime | None = None,
    weekly: bool = False,
) -> dict[str, Any] | None:
    """Check if the daily schedule is due and invoke ``trigger_fn`` at most once per day."""
    root = Path(reports_root)
    now = now_dt.astimezone(SHANGHAI_TZ) if now_dt else datetime.now(SHANGHAI_TZ)
    if now.weekday() not in (SATURDAY if weekly else WEEKDAYS):
        return None
    today_str = now.strftime("%Y-%m-%d")
    with file_lock(root / SCHEDULE_LOCK):
        saved = _load_schedule_merged(root)
        cfg = _weekly_schedule(saved) if weekly else saved
        if not cfg.get("enabled") or _last_triggered_date(cfg) == today_str:
            return None
        raw_time = str(cfg.get("trigger_at") or "00:00")
        if not TIME_HHMM_RE.fullmatch(raw_time):
            return None
        hour, minute = (int(part) for part in raw_time.split(":"))
        due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < due or now > due + timedelta(minutes=_grace_minutes(saved)):
            return None
        cfg["last_trigger_date"] = today_str
        cfg["last_triggered_date"] = today_str
        cfg["last_triggered_at"] = now.isoformat(timespec="seconds")
        try:
            payload = {**saved, **cfg}
            payload["trigger_source"] = "weekly_schedule" if weekly else "daily_schedule"
            if weekly:
                payload["deadline_at"] = ""
                payload["is_official_main"] = False
            started = trigger_fn(payload)
            cfg["last_status"] = "started"
            cfg["last_batch_id"] = str(started.get("batch_id") or "")
        except Exception as exc:
            logger.warning("Scheduled daily trigger skipped or failed: %s", exc)
            cfg["last_status"] = "skipped_busy" if "运行" in str(exc) else "error"
            started = {"status": cfg["last_status"], "error": str(exc)}
        if weekly:
            saved["weekly_history"] = {
                key: value for key, value in cfg.items() if key.startswith("last_")
            }
        atomic_write_json(root / SCHEDULE_FILENAME, saved)
        return dict(started)


class DailyScheduler:
    """Background daemon polling the daily schedule file once every ``poll_seconds``."""

    def __init__(
        self,
        reports_root: Path,
        trigger_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        *,
        poll_seconds: float = 30.0,
    ) -> None:
        self._reports_root = Path(reports_root)
        self._trigger_fn = trigger_fn
        self._poll_seconds = max(1.0, float(poll_seconds))
        self._stop_event = Event()
        self._thread: Thread | None = None

    def start(self) -> None:
        """Start the background scheduler thread idempotently."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = Thread(target=self._loop, name="mem-eval-daily-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the scheduler thread to exit and wait briefly."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop_event.wait(self._poll_seconds):
            try:
                for weekly in (False, True):
                    check_and_run_scheduled_daily(
                        self._reports_root, trigger_fn=self._trigger_fn, weekly=weekly
                    )
            except Exception as exc:
                logger.warning("DailyScheduler tick failed: %s", exc)
