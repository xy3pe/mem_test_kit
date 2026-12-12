"""Routine evaluation plans (weekday daily + Saturday LoCoMo weekly): persistence and scheduler.

Each plan has its own enable switch, targets, SUT source, trigger time, deadline, sampling
preset, and trigger history in ``<reports_root>/.routine-plans.json``. A legacy
``.daily-schedule.json`` is converted once on first read and left in place for rollback.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.routine_origin import PLAN_DAILY, PLAN_IDS, PLAN_WEEKLY
from mem_eval_workbench.server.config import DEFAULT_SUT_REF, DEFAULT_SUT_REPO
from mem_eval_workbench.server.errors import ConflictError, NotFoundError

logger = logging.getLogger(__name__)

PLANS_FILENAME = ".routine-plans.json"
PLANS_LOCK = ".routine-plans.lock"
LEGACY_SCHEDULE_FILENAME = ".daily-schedule.json"
TIME_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_HISTORY_KEYS = ("last_triggered_at", "last_status", "last_batch_id", "last_triggered_date")

DAILY_PRESETS: tuple[dict[str, str], ...] = (
    {"id": "daily_1152", "label": "1152 题正式日评"},
    {"id": "daily_862", "label": "862 题旧版日评"},
    {"id": "daily_422", "label": "422 题旧版日评"},
    {"id": "smoke_8", "label": "8 题快速冒烟"},
)
WEEKLY_PRESETS: tuple[dict[str, str], ...] = (
    {"id": "locomo_refined_full", "label": "LoCoMo Refined 全量（1,382 题）"},
)


@dataclass(frozen=True)
class PlanSpec:
    """Fixed identity of one routine plan; editable fields live in the plans file."""

    plan_id: str
    label: str
    weekdays: tuple[int, ...]
    weekday_label: str
    presets: tuple[dict[str, str], ...]
    default_deadline: str
    is_official_main: bool | None

    @property
    def preset_ids(self) -> frozenset[str]:
        return frozenset(item["id"] for item in self.presets)


PLAN_SPECS: dict[str, PlanSpec] = {
    PLAN_DAILY: PlanSpec(
        PLAN_DAILY, "工作日日评", (0, 1, 2, 3, 4), "周一至周五", DAILY_PRESETS, "08:00", None
    ),
    PLAN_WEEKLY: PlanSpec(PLAN_WEEKLY, "LoCoMo 周评", (5,), "每周六", WEEKLY_PRESETS, "", False),
}


def plan_spec(plan_id: str) -> PlanSpec:
    """Return the spec for ``plan_id`` or raise ``NotFoundError``."""
    spec = PLAN_SPECS.get(str(plan_id or ""))
    if spec is None:
        raise NotFoundError(f"未知的例行计划: {plan_id}")
    return spec


def all_sampling_presets() -> list[dict[str, str]]:
    """Return every preset accepted by any routine plan (for custom manual runs)."""
    return [dict(item) for spec in PLAN_SPECS.values() for item in spec.presets]


def default_plan(spec: PlanSpec, available_targets: list[dict[str, Any]] | None = None) -> dict:
    """Return the default (disabled) configuration for one plan."""
    return {
        "enabled": False,
        "trigger_at": "00:00",
        "deadline_at": spec.default_deadline,
        "targets": [t["id"] for t in (available_targets or []) if t.get("enabled")],
        "sampling_preset": spec.presets[0]["id"],
        "sut_mode": "branch",
        "sut_repo": DEFAULT_SUT_REPO,
        "sut_ref": DEFAULT_SUT_REF,
        "sut_mr": "",
        "update_kit": True,
        "update_competitors": True,
        "misfire_grace_minutes": 15,
        **{key: "" for key in _HISTORY_KEYS},
    }


def _legacy_to_plans(legacy: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    shared_fields = (
        "enabled",
        "targets",
        "sut_mode",
        "sut_repo",
        "sut_ref",
        "sut_mr",
        "update_kit",
        "update_competitors",
        "misfire_grace_minutes",
    )
    daily_fields = ("trigger_at", "deadline_at", "sampling_preset", *_HISTORY_KEYS)
    shared = {key: legacy[key] for key in shared_fields if key in legacy}
    daily = {**shared, **{key: legacy[key] for key in daily_fields if key in legacy}}
    daily["last_triggered_date"] = str(
        legacy.get("last_triggered_date") or legacy.get("last_trigger_date") or ""
    )
    history = legacy["weekly_history"] if isinstance(legacy.get("weekly_history"), dict) else {}
    weekly = {**shared, **{k: history[k] for k in _HISTORY_KEYS[:3] if k in history}}
    weekly["last_triggered_date"] = str(
        history.get("last_triggered_date") or history.get("last_trigger_date") or ""
    )
    return {PLAN_DAILY: daily, PLAN_WEEKLY: weekly}


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(doc, dict):
        raise ValueError(f"例行计划文件格式错误: {path.name}")
    return doc


def _load_saved_plans(root: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """Read the legacy file only when the new file does not exist."""
    doc = _read_json_dict(root / PLANS_FILENAME)
    if doc is not None:
        raw = doc.get("plans")
        if (
            doc.get("schema_version") != 1
            or not isinstance(raw, dict)
            or not all(isinstance(raw.get(pid), dict) for pid in PLAN_IDS)
        ):
            raise ValueError("例行计划文件格式或版本错误")
        return {pid: dict(raw[pid]) for pid in PLAN_IDS}, False
    legacy = _read_json_dict(root / LEGACY_SCHEDULE_FILENAME)
    if legacy is not None:
        return _legacy_to_plans(legacy), True
    return {pid: {} for pid in PLAN_IDS}, False


def _merge(saved: Mapping[str, dict[str, Any]], available_targets: list | None) -> dict:
    merged: dict[str, dict[str, Any]] = {}
    for pid, spec in PLAN_SPECS.items():
        cfg = default_plan(spec, available_targets)
        cfg.update(saved.get(pid) or {})
        cfg.update(_validate_plan_payload(spec, cfg, None))
        merged[pid] = cfg
    return merged


def _write_plans(root: Path, plans: Mapping[str, dict[str, Any]]) -> None:
    atomic_write_json(root / PLANS_FILENAME, {"schema_version": 1, "plans": dict(plans)})


def load_plans(reports_root: Path, *, available_targets: list | None = None) -> dict:
    """Load merged plan configurations, persisting a one-time legacy conversion."""
    root = Path(reports_root)
    saved, needs_write = _load_saved_plans(root)
    if needs_write:
        with file_lock(root / PLANS_LOCK):
            saved, needs_write = _load_saved_plans(root)
            if needs_write:
                _write_plans(root, saved)
                logger.info("Converted %s into %s", LEGACY_SCHEDULE_FILENAME, PLANS_FILENAME)
    return _merge(saved, available_targets)


def _grace_minutes(cfg: Mapping[str, Any]) -> int:
    raw = cfg.get("misfire_grace_minutes", 15)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 15
    return max(1, min(int(raw), 120))


def compute_next_trigger(
    cfg: Mapping[str, Any],
    spec: PlanSpec,
    *,
    now_dt: datetime | None = None,
) -> str | None:
    """Compute the next Asia/Shanghai ISO trigger timestamp of an enabled plan."""
    raw_time = str(cfg.get("trigger_at") or "00:00").strip()
    if not cfg.get("enabled") or not TIME_HHMM_RE.fullmatch(raw_time):
        return None
    hour, minute = (int(part) for part in raw_time.split(":"))
    now = now_dt.astimezone(SHANGHAI_TZ) if now_dt else datetime.now(SHANGHAI_TZ)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    fired_today = str(cfg.get("last_triggered_date") or "") == now.strftime("%Y-%m-%d")
    if fired_today or (candidate <= now and not _due(cfg, spec, now)):
        candidate += timedelta(days=1)
    while candidate.weekday() not in spec.weekdays:
        candidate += timedelta(days=1)
    return candidate.isoformat(timespec="seconds")


def detect_host_daily_cron() -> bool:
    """Return True if the current user's crontab contains a legacy daily.sh entry."""
    try:
        res = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, timeout=1.5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if res.returncode != 0:
        return False
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("#") and ("daily.sh" in line or "daily_runner" in line):
            return True
    return False


def plan_view(plan_id: str, cfg: Mapping[str, Any], *, now_dt: datetime | None = None) -> dict:
    """Return one plan enriched with display metadata and its next trigger time."""
    spec = plan_spec(plan_id)
    return {
        **cfg,
        "id": plan_id,
        "label": spec.label,
        "weekday_label": spec.weekday_label,
        "sampling_presets": [dict(item) for item in spec.presets],
        "next_trigger_at": compute_next_trigger(cfg, spec, now_dt=now_dt),
    }


def list_routine_plans(
    reports_root: Path,
    *,
    available_targets: list[dict[str, Any]] | None = None,
    recent_sources: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Return all routine plans plus shared editor metadata."""
    plans = load_plans(reports_root, available_targets=available_targets)
    return {
        "plans": [plan_view(pid, plans[pid]) for pid in PLAN_IDS],
        "available_targets": available_targets or [],
        "recent_sources": recent_sources or [],
        "default_repo_url": DEFAULT_SUT_REPO,
        "default_ref": DEFAULT_SUT_REF,
        "host_cron_detected": detect_host_daily_cron(),
    }


def _validate_plan_payload(
    spec: PlanSpec, payload: Mapping[str, Any], valid_target_ids: set[str] | None
) -> dict[str, Any]:
    enabled = payload.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    trigger_at = str(payload.get("trigger_at") or "00:00").strip()
    if not TIME_HHMM_RE.fullmatch(trigger_at):
        raise ValueError("trigger_at 必须是 HH:MM 格式（00:00-23:59）")
    deadline_at = str(payload.get("deadline_at", spec.default_deadline) or "").strip()
    if deadline_at and not TIME_HHMM_RE.fullmatch(deadline_at):
        raise ValueError("deadline_at 必须为空或 HH:MM 格式")
    preset = str(payload.get("sampling_preset") or spec.presets[0]["id"]).strip()
    if preset not in spec.preset_ids:
        raise ValueError(f"{spec.label}不支持采样档位: {preset}")
    raw_targets = payload.get("targets")
    if not isinstance(raw_targets, list):
        raise ValueError("targets 必须是目标 ID 列表")
    targets = list(
        dict.fromkeys(str(t).strip() for t in raw_targets if isinstance(t, str) and t.strip())
    )
    if enabled and not targets:
        raise ValueError(f"启用{spec.label}时至少需要选择 1 个评测目标")
    unknown = [t for t in targets if valid_target_ids is not None and t not in valid_target_ids]
    if unknown:
        raise ValueError(f"未知的例行评测目标: {', '.join(unknown)}")
    sut_mode = str(payload.get("sut_mode") or "branch").strip()
    if sut_mode not in ("branch", "mr", "default"):
        raise ValueError("sut_mode 必须为 branch、mr 或 default")
    if sut_mode == "mr" and not str(payload.get("sut_mr") or "").strip():
        raise ValueError("PR 模式请填写 PR 号或链接")
    return {
        "enabled": enabled,
        "trigger_at": trigger_at,
        "deadline_at": deadline_at,
        "targets": targets,
        "sampling_preset": preset,
        "sut_mode": sut_mode,
        "sut_repo": str(payload.get("sut_repo") or DEFAULT_SUT_REPO).strip(),
        "sut_ref": str(payload.get("sut_ref") or DEFAULT_SUT_REF).strip(),
        "sut_mr": str(payload.get("sut_mr") or "").strip(),
        "update_kit": bool(payload.get("update_kit", True)),
        "update_competitors": bool(payload.get("update_competitors", True)),
    }


def save_routine_plan(
    reports_root: Path,
    plan_id: str,
    payload: Mapping[str, Any],
    *,
    available_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate and atomically save one plan, preserving its trigger history."""
    spec = plan_spec(plan_id)
    valid_ids = {t["id"] for t in available_targets} if available_targets is not None else None
    validated = _validate_plan_payload(spec, payload, valid_ids)
    root = Path(reports_root)
    with file_lock(root / PLANS_LOCK):
        saved, _ = _load_saved_plans(root)
        saved[plan_id] = {**saved.get(plan_id, {}), **validated}
        _write_plans(root, saved)
    return plan_view(plan_id, _merge(saved, available_targets)[plan_id])


def manual_run_payload(
    reports_root: Path,
    plan_id: str,
    *,
    available_targets: list[dict[str, Any]],
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate one-off overrides against the plan without changing its saved settings."""
    spec = plan_spec(plan_id)
    cfg = load_plans(reports_root, available_targets=available_targets)[plan_id]
    if overrides:
        if "suite_config" in overrides:
            raise ValueError("例行计划不能使用外部套件配置")
        cfg = {**cfg, **overrides}
        if "sut_mode" not in overrides:
            if overrides.get("sut_mr"):
                cfg["sut_mode"] = "mr"
            elif overrides.get("sut_ref"):
                cfg["sut_mode"] = "branch"
    validated = _validate_plan_payload(spec, cfg, {t["id"] for t in available_targets})
    payload = plan_run_payload(plan_id, validated)
    if overrides and overrides.get("is_official_main") is False:
        payload["is_official_main"] = False
    return payload


def plan_run_payload(plan_id: str, cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Build the ``start_daily_run`` payload for one plan configuration."""
    spec = plan_spec(plan_id)
    if not cfg.get("targets"):
        raise ValueError(f"{spec.label}至少需要选择 1 个评测目标")
    payload: dict[str, Any] = {
        "targets": list(cfg.get("targets") or []),
        "sampling_preset": str(cfg.get("sampling_preset") or spec.presets[0]["id"]),
        "deadline_at": str(cfg.get("deadline_at") or ""),
        "sut_repo": str(cfg.get("sut_repo") or DEFAULT_SUT_REPO),
        "sut_ref": str(cfg.get("sut_ref") or DEFAULT_SUT_REF),
        "sut_mr": str(cfg.get("sut_mr") or "") if cfg.get("sut_mode") == "mr" else "",
        "update_kit": bool(cfg.get("update_kit", True)),
        "update_competitors": bool(cfg.get("update_competitors", True)),
    }
    if spec.is_official_main is not None:
        payload["is_official_main"] = spec.is_official_main
    return payload


TriggerFn = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]


def _due(cfg: Mapping[str, Any], spec: PlanSpec, now: datetime) -> bool:
    raw_time = str(cfg.get("trigger_at") or "00:00")
    if not cfg.get("enabled") or now.weekday() not in spec.weekdays:
        return False
    if not TIME_HHMM_RE.fullmatch(raw_time):
        return False
    if str(cfg.get("last_triggered_date") or "") == now.strftime("%Y-%m-%d"):
        return False
    hour, minute = (int(part) for part in raw_time.split(":"))
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return due <= now <= due + timedelta(minutes=_grace_minutes(cfg))


def check_and_run_due_plans(
    reports_root: Path,
    *,
    trigger_fn: TriggerFn,
    now_dt: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Fire every due plan at most once per day; return ``{plan_id: launch_result}``."""
    root = Path(reports_root)
    now = now_dt.astimezone(SHANGHAI_TZ) if now_dt else datetime.now(SHANGHAI_TZ)
    fired: dict[str, dict[str, Any]] = {}
    with file_lock(root / PLANS_LOCK):
        saved, migrate = _load_saved_plans(root)
        merged = _merge(saved, None)
        for pid in PLAN_IDS:
            cfg = merged[pid]
            if not _due(cfg, PLAN_SPECS[pid], now):
                continue
            history: dict[str, Any] = {
                "last_triggered_date": now.strftime("%Y-%m-%d"),
                "last_triggered_at": now.isoformat(timespec="seconds"),
            }
            try:
                started = trigger_fn(pid, plan_run_payload(pid, cfg))
                history.update(
                    last_status="started", last_batch_id=str(started.get("batch_id") or "")
                )
                fired[pid] = dict(started)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("Routine plan %s trigger skipped or failed: %s", pid, exc)
                history.update(
                    last_status="skipped_busy" if isinstance(exc, ConflictError) else "error"
                )
                history["last_batch_id"] = ""
                fired[pid] = {"status": history["last_status"], "error": str(exc)}
            saved[pid] = {**saved.get(pid, {}), **history}
        if fired or migrate:
            _write_plans(root, saved)
    return fired


def sync_routine_targets(
    reports_root: Path,
    *,
    added_target_id: str | None = None,
    removed_target_id: str | None = None,
) -> None:
    """Propagate routine profile enrollment changes into every saved plan's targets."""
    root = Path(reports_root)
    if not (root / PLANS_FILENAME).is_file() and not (root / LEGACY_SCHEDULE_FILENAME).is_file():
        return
    with file_lock(root / PLANS_LOCK):
        saved, needs_write = _load_saved_plans(root)
        merged = _merge(saved, None)
        for pid in PLAN_IDS:
            if "targets" not in saved[pid]:
                continue  # An unsaved plan still inherits all enabled targets.
            targets = list(merged[pid].get("targets") or [])
            if added_target_id and added_target_id not in targets:
                targets.append(added_target_id)
            if removed_target_id:
                targets = [t for t in targets if t != removed_target_id]
            if targets != list(merged[pid].get("targets") or []):
                saved[pid] = {**saved.get(pid, {}), "targets": targets}
                if not targets:
                    saved[pid]["enabled"] = False
                needs_write = True
        if needs_write:
            _write_plans(root, saved)


class RoutineScheduler:
    """Background daemon polling routine plans once every ``poll_seconds``."""

    def __init__(self, reports_root: Path, trigger_fn: TriggerFn, *, poll_seconds: float = 30.0):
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
        self._thread = Thread(target=self._loop, name="mem-eval-routine-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the scheduler thread to exit and wait briefly."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop_event.wait(self._poll_seconds):
            try:
                check_and_run_due_plans(self._reports_root, trigger_fn=self._trigger_fn)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("RoutineScheduler tick failed: %s", exc)


__all__ = [
    "LEGACY_SCHEDULE_FILENAME",
    "PLANS_FILENAME",
    "PLAN_SPECS",
    "PlanSpec",
    "RoutineScheduler",
    "all_sampling_presets",
    "check_and_run_due_plans",
    "compute_next_trigger",
    "list_routine_plans",
    "load_plans",
    "manual_run_payload",
    "plan_run_payload",
    "plan_spec",
    "plan_view",
    "save_routine_plan",
    "sync_routine_targets",
]
