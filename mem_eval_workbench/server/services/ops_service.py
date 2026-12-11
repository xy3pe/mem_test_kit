"""Operational services: retention prune, disk readiness, and regression alert policy."""

from __future__ import annotations

import json
import math
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval_workbench.server.errors import ConflictError

ALERT_POLICY_FILE = "alert-policy.json"
ALERT_POLICY_LOCK = ".alert-policy.lock"

DEFAULT_ALERT_POLICY: dict[str, Any] = {
    "schema_version": 1,
    "enabled": False,
    "webhook_url": "",
    "max_score_drop_pct": 3.0,
    "max_retrieval_p95_increase_pct": 25.0,
    "notify_on_judge_change": True,
}


def _validate_webhook_url(raw_url: str) -> None:
    if len(raw_url) > 512 or any(ord(ch) < 32 for ch in raw_url) or "$" in raw_url:
        raise ValueError("webhook_url 包含非法字符")
    parsed = urlsplit(raw_url)
    bad_scheme = parsed.scheme not in {"http", "https"} or not parsed.hostname
    has_creds = bool(parsed.username or parsed.password)
    if bad_scheme or has_creds:
        raise ValueError("webhook_url 必须是无内嵌凭据的 HTTP(S) 地址")


def _validate_bounded_float(
    payload: Mapping[str, Any],
    key: str,
    default: float,
    bounds: tuple[float, float],
) -> float:
    raw = payload.get(key, default)
    is_num = not isinstance(raw, bool) and isinstance(raw, (int, float))
    if not is_num or not math.isfinite(float(raw)):
        raise ValueError(f"{key} 必须是有效数值")
    val = float(raw)
    low, high = bounds
    if not low <= val <= high:
        raise ValueError(f"{key} 必须在 {low} 至 {high} 之间")
    return val


def validate_alert_policy(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a regression webhook alert policy payload."""
    if not isinstance(payload, Mapping):
        raise ValueError("告警策略必须是对象")
    enabled = payload.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    raw_url = str(payload.get("webhook_url") or "").strip()
    if enabled and not raw_url:
        raise ValueError("启用 Webhook 告警时必须填写 webhook_url")
    if raw_url:
        _validate_webhook_url(raw_url)
    notify_judge = payload.get("notify_on_judge_change", True)
    if not isinstance(notify_judge, bool):
        raise ValueError("notify_on_judge_change 必须是布尔值")
    return {
        "schema_version": 1,
        "enabled": enabled,
        "webhook_url": raw_url,
        "max_score_drop_pct": _validate_bounded_float(
            payload, "max_score_drop_pct", 3.0, (0.1, 50.0)
        ),
        "max_retrieval_p95_increase_pct": _validate_bounded_float(
            payload, "max_retrieval_p95_increase_pct", 25.0, (5.0, 200.0)
        ),
        "notify_on_judge_change": notify_judge,
    }


def get_alert_policy(root: Path) -> dict[str, Any]:
    """Read the persisted alert policy or return the safe default."""
    fpath = Path(root) / ALERT_POLICY_FILE
    if not fpath.is_file():
        return dict(DEFAULT_ALERT_POLICY)
    try:
        raw = json.loads(fpath.read_text(encoding="utf-8"))
        return validate_alert_policy(raw)
    except (OSError, ValueError):
        return dict(DEFAULT_ALERT_POLICY)


def save_alert_policy(root: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and atomically persist the regression webhook alert policy."""
    base = Path(root)
    validated = validate_alert_policy(payload)
    with file_lock(base / ALERT_POLICY_LOCK):
        atomic_write_json(base / ALERT_POLICY_FILE, validated)
    return validated


def alert_env_overrides(root: Path | None) -> dict[str, str]:
    """Translate the persisted alert policy into runner environment overrides."""
    if root is None:
        return {}
    policy = get_alert_policy(Path(root))
    if not policy["enabled"] or not policy["webhook_url"]:
        return {}
    return {
        "DAILY_NOTIFY_WEBHOOK_URL": policy["webhook_url"],
        "DAILY_GATE_MAX_SCORE_DROP_PCT": str(policy["max_score_drop_pct"]),
        "DAILY_GATE_MAX_RETRIEVAL_P95_INCREASE_PCT": str(policy["max_retrieval_p95_increase_pct"]),
        "DAILY_NOTIFY_ON_JUDGE_CHANGE": (
            "true" if policy.get("notify_on_judge_change") else "false"
        ),
    }


def _default_prune_fn() -> Callable[..., dict[str, Any]]:
    from mem_eval_workbench.daily.retention import prune_reports_root

    return prune_reports_root


def run_maintenance_prune(
    reports_root: Path,
    *,
    prune_fn: Callable[..., dict[str, Any]] | None = None,
    keep_days: Any = 7,
    apply: Any = False,
    skip_backend: Any = False,
) -> dict[str, Any]:
    """Dry-run or apply daily retention pruning safely from the workbench."""
    invalid_days = isinstance(keep_days, bool) or not isinstance(keep_days, int)
    if invalid_days or not 1 <= keep_days <= 365:
        raise ValueError("keep_days 必须是 1 至 365 的整数")
    if not isinstance(apply, bool) or not isinstance(skip_backend, bool):
        raise ValueError("apply 与 skip_backend 必须是布尔值")
    target_fn = prune_fn or _default_prune_fn()
    try:
        return target_fn(
            Path(reports_root).resolve(),
            keep_days=keep_days,
            apply=apply,
            skip_backend=skip_backend,
        )
    except SystemExit as exc:
        msg = str(exc).strip() or "当前已有例行评测或磁盘清理正在执行，请稍后再试"
        raise ConflictError(msg) from exc


def check_disk_readiness(path: Path, min_free_gb: float = 1.0) -> dict[str, Any]:
    """Inspect free disk space at ``path`` using ``daily.retention`` if available."""
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        from mem_eval_workbench.daily.retention import check_disk_watermark

        result = check_disk_watermark(probe)
        if isinstance(result, Mapping):
            data = dict(result)
            free_gb = (
                float(data["free_gb"])
                if "free_gb" in data
                else round(float(data.get("free_bytes") or 0.0) / (1024**3), 2)
            )
            data["free_gb"] = free_gb
            data["ok"] = str(data.get("status") or "ok") != "block" and free_gb >= min_free_gb
            data["min_free_gb"] = min_free_gb
            return data
    except (ImportError, OSError, TypeError, ValueError):
        pass
    usage = shutil.disk_usage(probe)
    free_gb = round(usage.free / (1024**3), 2)
    return {
        "ok": free_gb >= min_free_gb,
        "free_gb": free_gb,
        "min_free_gb": min_free_gb,
        "path": str(probe),
    }
