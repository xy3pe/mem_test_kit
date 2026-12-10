"""Console operational helpers: daily_prune retention cleanup & regression gate webhook policy."""

from __future__ import annotations

import fcntl
import json
import math
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlsplit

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


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)
        fh.flush()
        os.fsync(fh.fileno())
        tmp = fh.name
    os.replace(tmp, path)


def validate_alert_policy(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("告警策略必须是对象")
    enabled = payload.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值")
    raw_url = str(payload.get("webhook_url") or "").strip()
    if enabled and not raw_url:
        raise ValueError("启用 Webhook 告警时必须填写 webhook_url")
    if raw_url:
        if len(raw_url) > 512 or any(ord(c) < 32 for c in raw_url) or "$" in raw_url:
            raise ValueError("webhook_url 包含非法字符")
        parsed = urlsplit(raw_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("webhook_url 必须是无内嵌凭据的 HTTP(S) 地址")

    def _num(key: str, default: float, low: float, high: float) -> float:
        raw = payload.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            raise ValueError(f"{key} 必须是有效数值")
        val = float(raw)
        if not (low <= val <= high):
            raise ValueError(f"{key} 必须在 {low} 至 {high} 之间")
        return val

    notify_judge = payload.get("notify_on_judge_change", True)
    if type(notify_judge) is not bool:
        raise ValueError("notify_on_judge_change 必须是布尔值")

    return {
        "schema_version": 1,
        "enabled": enabled,
        "webhook_url": raw_url,
        "max_score_drop_pct": _num("max_score_drop_pct", 3.0, 0.1, 50.0),
        "max_retrieval_p95_increase_pct": _num("max_retrieval_p95_increase_pct", 25.0, 5.0, 200.0),
        "notify_on_judge_change": notify_judge,
    }


def get_alert_policy(root: Path) -> dict[str, Any]:
    root = Path(root)
    fpath = root / ALERT_POLICY_FILE
    if not fpath.is_file():
        return dict(DEFAULT_ALERT_POLICY)
    try:
        raw = json.loads(fpath.read_text(encoding="utf-8"))
        return validate_alert_policy(raw)
    except (OSError, ValueError):
        return dict(DEFAULT_ALERT_POLICY)


def save_alert_policy(root: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    root = Path(root)
    validated = validate_alert_policy(payload)
    with _lock(root / ALERT_POLICY_LOCK):
        _write_json_atomic(root / ALERT_POLICY_FILE, validated)
    return validated


def alert_env_overrides(root: Path | None) -> dict[str, str]:
    if root is None:
        return {}
    policy = get_alert_policy(Path(root))
    if not policy["enabled"] or not policy["webhook_url"]:
        return {}
    return {
        "DAILY_NOTIFY_WEBHOOK_URL": policy["webhook_url"],
        "DAILY_GATE_MAX_SCORE_DROP_PCT": str(policy["max_score_drop_pct"]),
        "DAILY_GATE_MAX_RETRIEVAL_P95_INCREASE_PCT": str(policy["max_retrieval_p95_increase_pct"]),
        "DAILY_NOTIFY_ON_JUDGE_CHANGE": "true" if policy.get("notify_on_judge_change") else "false",
    }


def run_maintenance_prune(
    reports_root: Path,
    *,
    prune_fn: Callable[..., dict[str, Any]],
    keep_days: int = 7,
    apply: bool = False,
    skip_backend: bool = False,
) -> dict[str, Any]:
    """Dry-run or apply daily_prune.prune_reports_root safely from the console."""
    if isinstance(keep_days, bool) or not isinstance(keep_days, int) or not 1 <= keep_days <= 365:
        raise ValueError("keep_days 必须是 1 至 365 的整数")
    if not isinstance(apply, bool) or not isinstance(skip_backend, bool):
        raise ValueError("apply 与 skip_backend 必须是布尔值")
    from . import daily_console as tasks_mod

    try:
        return prune_fn(
            Path(reports_root).resolve(),
            keep_days=keep_days,
            apply=apply,
            skip_backend=skip_backend,
        )
    except SystemExit as exc:
        msg = str(exc).strip() or "当前已有例行评测或磁盘清理正在执行，请稍后再试"
        raise tasks_mod.Conflict(msg) from exc


_BACKEND_FACTORY: ContextVar[Callable[..., Any] | None] = ContextVar(
    "_BACKEND_FACTORY", default=None
)


def get_backend_factory() -> Callable[..., Any] | None:
    """Return the scoped ephemeral backend factory injected by the workbench."""
    return _BACKEND_FACTORY.get()


@contextmanager
def use_backend_factory(factory: Callable[..., Any]) -> Iterator[None]:
    """Scoped context manager injecting the ephemeral backend factory from workbench."""
    token = _BACKEND_FACTORY.set(factory)
    try:
        yield
    finally:
        _BACKEND_FACTORY.reset(token)
