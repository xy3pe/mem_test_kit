"""Task storage, file locking, cache policy/usage, routine flags, and port conflict checks."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import socket
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import environment_service as environments
from mem_eval_workbench.server.services.profile_store import normalize_slug
from mem_eval_workbench.server.services.report_projection import task_report_summary

TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
HISTORICAL_CACHE: dict[str, bool] = {"llm": True, "embedding": True}
CACHE_SCOPES = ("isolated", "shared_ro", "shared")
BACKEND_MODES = ("external", "ephemeral-docker")


def now_iso() -> str:
    """Return current UTC ISO-8601 timestamp."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    """Read UTF-8 JSON content from ``path``."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: Path, obj: Any) -> None:
    """Atomically write UTF-8 JSON content to ``path`` with 0o600 permissions."""
    atomic_write_json(path, obj, mode=0o600)


def task_dir(root: Path, ident: str) -> Path:
    """Resolve and validate an existing 32-hex task directory under ``root``."""
    if not isinstance(ident, str) or not TASK_ID_RE.fullmatch(ident):
        raise FileNotFoundError("任务不存在")
    folder = (Path(root) / ident).resolve()
    if not folder.is_relative_to(Path(root).resolve()) or not (folder / "task.json").is_file():
        raise FileNotFoundError("任务不存在")
    return folder


def read_task(folder: Path, *, check_report: bool = True) -> dict[str, Any]:
    """Read a task's ``task.json`` and normalize legacy fields."""
    doc = read_json(Path(folder) / "task.json")
    if not isinstance(doc, dict) or doc.get("id") != folder.name:
        raise ValueError("任务元数据缺失或与目录不匹配")
    cfg = doc.get("config")
    if isinstance(cfg, dict):
        subject = cfg.get("subject_id", "agent_memory")
        cfg.setdefault("subject_id", subject)
        cfg.setdefault("cache", dict(HISTORICAL_CACHE))
        cfg.setdefault("cache_scope", "isolated")
        if subject == "agent_memory":
            cfg.setdefault("backend_mode", "external")
            cfg.setdefault("access_mode", "sdk")
        cfg.setdefault("environment", environments.default_environment(subject))
    if check_report:
        doc["has_report"] = task_report_summary(folder) is not None
    doc.setdefault("daily_routine", False)
    doc.setdefault("routine_config_group", "")
    doc.setdefault("routine_target_id", "")
    return doc


def validate_cache(value: Any) -> dict[str, bool]:
    """Validate LLM & embedding boolean cache toggles."""
    valid_keys = set(environments.CACHE_DATABASES.keys())
    if (
        not isinstance(value, Mapping)
        or set(value.keys()) != valid_keys
        or not all(isinstance(v, bool) for v in value.values())
    ):
        raise ValueError("LLM 和 Embedding 缓存开关必须分别为布尔值")
    return {k: bool(v) for k, v in value.items()}


def validate_cache_scope(value: Any) -> str:
    """Validate task cache sharing scope."""
    if not isinstance(value, str) or value not in CACHE_SCOPES:
        raise ValueError("缓存目录策略必须为 isolated、shared_ro 或 shared")
    return value


def validate_backend_mode(value: Any) -> str:
    """Validate task backend mode."""
    if not isinstance(value, str) or value not in BACKEND_MODES:
        raise ValueError("后端模式必须为 external 或 ephemeral-docker")
    return value


def cache_defaults(root: Path) -> dict[str, bool]:
    """Return global default cache toggles stored under ``root``."""
    fallback = dict(environments.profiles().get("cache_defaults") or HISTORICAL_CACHE)
    path = Path(root) / "cache-defaults.json"
    if not path.is_file():
        return fallback
    try:
        return validate_cache(read_json(path))
    except (OSError, ValueError):
        return fallback


def update_cache_default(root: Path, change: Any) -> dict[str, bool]:
    """Update one or both default cache toggles atomically."""
    if not isinstance(change, Mapping) or not change:
        raise ValueError("请提供要更新的缓存默认开关")
    invalid_keys = set(change) - set(environments.CACHE_DATABASES)
    if invalid_keys or any(not isinstance(v, bool) for v in change.values()):
        raise ValueError("缓存默认开关仅支持 llm 与 embedding 布尔字段")
    policy = {**cache_defaults(root), **{k: bool(v) for k, v in change.items()}}
    write_json(Path(root) / "cache-defaults.json", policy)
    return policy


def cache_usage(root: Path, bench: Path) -> dict[str, Any]:
    """Measure shared daily cache and isolated per-task cache disk usage."""
    shared_dir = Path(bench) / "cache"
    task_dirs = [
        p.parent / "cache"
        for p in Path(root).glob("*/task.json")
        if TASK_ID_RE.fullmatch(p.parent.name) and (p.parent / "cache").is_dir()
    ]
    return {
        "shared": environments.cache_storage([shared_dir] if shared_dir.is_dir() else []),
        "tasks": environments.cache_storage(task_dirs),
    }


@contextmanager
def lock_task(folder: Path):
    """Acquire non-blocking exclusive lock on a task directory or raise ``ConflictError``."""
    lock_path = Path(folder) / "task.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConflictError("该任务正在运行或修改中，请稍后再试") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def is_file_locked_ro(path: Path) -> bool:
    """Return True if an exclusive flock is currently held on ``path``."""
    if not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
    except OSError:
        return False


def process_stamp(pid: int) -> str:
    """Linux start ticks distinguish a live child from a recycled PID."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return "zombie" if fields[0] == "Z" else fields[19]
    except (OSError, IndexError, UnicodeError):
        return ""


def process_matches(doc: Mapping[str, Any]) -> bool:
    pid = doc.get("pid")
    if not isinstance(pid, int) or not pid_alive(pid):
        return False
    stamp = process_stamp(pid)
    return stamp != "zombie" and (not doc.get("pid_start") or stamp == doc["pid_start"])


def pid_alive(pid: Any) -> bool:
    """Check whether a local process ID is currently alive."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def list_routine_configs(root: Path) -> list[dict[str, Any]]:
    """Return all legacy task drafts marked with ``daily_routine=True``."""
    rows: list[dict[str, Any]] = []
    for path in Path(root).glob("*/task.json"):
        if not TASK_ID_RE.fullmatch(path.parent.name):
            continue
        try:
            doc = read_task(path.parent)
        except (OSError, ValueError):
            continue
        if doc.get("daily_routine") and doc.get("status") == "draft":
            rows.append(doc)
    return sorted(rows, key=lambda item: (item.get("routine_order") or 9999, item["id"]))


def set_daily_routine(folder: Path, enabled: bool) -> dict[str, Any]:
    """Toggle ``daily_routine`` on a task draft."""
    with lock_task(folder):
        task = read_task(folder)
        if task.get("status") != "draft":
            raise ConflictError("仅草稿任务可调整每日例行配置")
        task["daily_routine"] = bool(enabled)
        if enabled:
            subject = str((task.get("config") or {}).get("subject_id") or "agent_memory")
            group = normalize_slug(
                str(task.get("routine_config_group") or task["config"]["name"]),
                f"routine_{task['id'][:8]}",
            )
            task["routine_config_group"] = group
            task["routine_target_id"] = str(task.get("routine_target_id") or f"{subject}__{group}")
        write_json(Path(folder) / "task.json", task)
        return task


def delete_task(folder: Path) -> dict[str, Any]:
    """Delete a non-running task directory cleanly."""
    with file_lock(folder.parent / ".launch.lock"), lock_task(folder):
        task = read_task(folder)
        if task.get("daily_batch_id") or task_busy(folder, task):
            raise ConflictError("运行中的任务不可删除，请先停止任务")
        tid = str(task["id"])
        shutil.rmtree(folder)
    return {"deleted": True, "id": tid}


def task_busy(folder: Path, task: Mapping[str, Any]) -> bool:
    if task.get("status") not in {"running", "queued", "stopping"}:
        return False
    if process_matches(task) or is_file_locked_ro(folder / "task.lock"):
        return True
    if task.get("status") != "queued":
        return False
    try:
        reserved = datetime.fromisoformat(str(task["started"]))
        return (datetime.now(UTC) - reserved).total_seconds() < 60
    except (TypeError, ValueError, KeyError):
        return False


def active_running_count(root: Path, *, exclude_id: str | None = None) -> int:
    """Count currently active local tasks under ``root``."""
    count = 0
    for path in Path(root).glob("*/task.json"):
        tid = path.parent.name
        if not TASK_ID_RE.fullmatch(tid) or tid == exclude_id:
            continue
        try:
            doc = read_json(path)
        except (OSError, ValueError):
            continue
        if task_busy(path.parent, doc):
            count += 1
    return count


def check_external_port_conflicts(
    root: Path,
    cfg: Mapping[str, Any],
    *,
    exclude_id: str | None = None,
) -> None:
    """Prevent two external-mode Agent Memory tasks from sharing live storage ports."""
    if cfg.get("subject_id", "agent_memory") != "agent_memory":
        return
    if cfg.get("backend_mode", "external") != "external":
        return
    wanted = {
        "redis_port": int(cfg.get("redis_port") or 16483),
        "es_port": int(cfg.get("es_port") or 19200),
        "milvus_port": int(cfg.get("milvus_port") or 19539),
    }
    for path in Path(root).glob("*/task.json"):
        tid = path.parent.name
        if not TASK_ID_RE.fullmatch(tid) or tid == exclude_id:
            continue
        try:
            other = read_json(path)
        except (OSError, ValueError):
            continue
        if not task_busy(path.parent, other):
            continue
        ocfg = other.get("config") or {}
        if ocfg.get("subject_id", "agent_memory") != "agent_memory":
            continue
        if ocfg.get("backend_mode", "external") != "external":
            continue
        defaults = {"redis_port": 16483, "es_port": 19200, "milvus_port": 19539}
        used = {int(ocfg.get(name) or default) for name, default in defaults.items()}
        for key, port in wanted.items():
            if port in used:
                raise ConflictError(f"端口 {port} ({key}) 正被运行中的任务 {tid[:8]} 占用")


def port_is_open(port: int) -> bool:
    """Return True if localhost TCP ``port`` accepts connections."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False
