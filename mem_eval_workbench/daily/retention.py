"""Retention, disk watermark, and orphan-process reclamation for daily evaluation runs.

Dry-run by default: nothing is deleted unless ``apply=True``.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.retention_backend import (
    REPORT_HTML_NAME,
    REPORT_JSON_NAME,
    REPORT_MD_NAME,
    dir_size_bytes,
    discover_all_run_stores,
    empty_backend_result,
    has_valid_report,
    inspect_and_prune_backend,
    parse_date_dir,
    resolve_as_of,
)

PRUNED_MANIFEST_NAME = "pruned-manifest.json"

_HEAVY_SUBDIRS = (
    "canonical-worker",
    "artifacts/canonical/history-builds",
    "artifacts/canonical/history-query-indexes",
    "artifacts/canonical/histories",
    "artifacts/canonical/queries",
    "artifacts/canonical/query-results",
    "scores",
    "llm-cache",
    "embedding-cache",
    "mem-db",
    "backend-data",
    ".backend-tmp",
)
_HEAVY_FILE_GLOBS = (
    "evidence-*.json",
    "history-*.json",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "*.sqlite3-wal",
    "*.sqlite3-shm",
)


@dataclass(frozen=True)
class PruneOptions:
    """Configuration options controlling ``prune_reports_root``."""

    keep_days: int = 7
    apply: bool = False
    as_of: str | date | None = None
    skip_backend: bool = False
    backend_only: bool = False
    include_unreported: bool = False
    acquire_lock: bool = True
    backend_factory: Callable[[Any], Any] | None = None


@dataclass(frozen=True)
class _PruneContext:
    all_store_paths: list[Path]
    opts: PruneOptions
    as_of_date: date
    summary: dict[str, Any]


def _collect_reclaimable_disk_paths(run_dir: Path, *, include_runtime: bool) -> list[Path]:
    targets: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        resolved = candidate.resolve()
        if resolved.exists() and resolved not in seen:
            seen.add(resolved)
            targets.append(resolved)

    for rel in _HEAVY_SUBDIRS:
        _add(run_dir / rel)
    if include_runtime:
        _add(run_dir / "runtime")
    for pattern in _HEAVY_FILE_GLOBS:
        for match in sorted(run_dir.glob(pattern)):
            if match.is_file():
                _add(match)
    return targets


def _remove_reclaimable_paths(
    child: Path,
    rel_dir: str,
    reclaimable: list[Path],
    *,
    apply: bool,
    errors: list[str],
) -> list[str]:
    if not apply:
        return [str(p.relative_to(child.resolve())) for p in reclaimable]
    removed_rel: list[str] = []
    for target_path in reclaimable:
        rel_part = str(target_path.relative_to(child.resolve()))
        try:
            if target_path.is_dir() and not target_path.is_symlink():
                shutil.rmtree(target_path)
            else:
                target_path.unlink(missing_ok=True)
            removed_rel.append(rel_part)
        except OSError as exc:
            errors.append(f"{rel_dir}/{rel_part}: {type(exc).__name__}: {exc}")
    return removed_rel


def _prune_run_dir(child: Path, date_name: str, ctx: _PruneContext) -> bool:
    summary = ctx.summary
    opts = ctx.opts
    summary["totals"]["runs_inspected"] += 1
    rel_dir = f"{date_name}/{child.name}"
    if not has_valid_report(child) and not opts.include_unreported:
        summary["totals"]["runs_skipped"] += 1
        summary["runs"].append(
            {
                "run_dir": rel_dir,
                "status": "skipped",
                "reason": "missing_or_corrupt_report",
                "reclaimed_bytes": 0,
            }
        )
        return True

    if opts.skip_backend:
        db_exists = (child / "runtime" / "run_store.sqlite3").is_file()
        backend_res = empty_backend_result(
            has_run_store=db_exists, safe_to_remove_runtime=not db_exists
        )
    else:
        backend_res = inspect_and_prune_backend(
            child,
            all_store_paths=ctx.all_store_paths,
            apply=opts.apply,
            backend_factory=opts.backend_factory,
        )

    for key in ("stores_eligible", "stores_deleted", "stores_skipped_active", "stores_failed"):
        summary["totals"][key] += backend_res[key]
    summary["errors"].extend(f"{rel_dir}: {err}" for err in backend_res["errors"])

    reclaimable = (
        []
        if opts.backend_only
        else _collect_reclaimable_disk_paths(
            child, include_runtime=bool(backend_res["safe_to_remove_runtime"])
        )
    )
    reclaim_bytes = sum(dir_size_bytes(path) for path in reclaimable)
    removed_rel = _remove_reclaimable_paths(
        child, rel_dir, reclaimable, apply=opts.apply, errors=summary["errors"]
    )
    did_work = bool(
        removed_rel
        or backend_res["stores_deleted"]
        or (not opts.apply and backend_res["stores_eligible"])
    )
    if did_work:
        summary["totals"]["runs_pruned"] += 1
        summary["totals"]["reclaimed_bytes"] += reclaim_bytes
        if opts.apply:
            atomic_write_json(
                child / PRUNED_MANIFEST_NAME,
                {
                    "schema_version": 1,
                    "pruned_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
                    "keep_days": opts.keep_days,
                    "as_of_date": ctx.as_of_date.isoformat(),
                    "deleted_store_ids": backend_res["deleted_store_ids"],
                    "removed_paths": removed_rel,
                    "reclaimed_bytes": reclaim_bytes,
                },
                mode=0o644,
            )

    status = (
        "pruned" if (opts.apply and did_work) else ("would_prune" if did_work else "already_clean")
    )
    summary["runs"].append(
        {
            "run_dir": rel_dir,
            "status": status,
            "backend": {
                "stores_eligible": backend_res["stores_eligible"],
                "stores_deleted": backend_res["stores_deleted"],
                "stores_skipped_active": backend_res["stores_skipped_active"],
                "stores_failed": backend_res["stores_failed"],
                "deleted_store_ids": backend_res["deleted_store_ids"],
            },
            "removed_paths": removed_rel,
            "reclaimed_bytes": reclaim_bytes,
        }
    )
    return False


def _prune_frozen_dirs(
    pending_frozen: list[Path],
    date_name: str,
    *,
    apply: bool,
    summary: dict[str, Any],
) -> None:
    for frozen_dir in pending_frozen:
        f_bytes = dir_size_bytes(frozen_dir)
        f_rel = f"{date_name}/{frozen_dir.name}"
        if apply:
            try:
                shutil.rmtree(frozen_dir)
                f_status = "removed"
            except OSError as exc:
                f_status = "error"
                summary["errors"].append(f"{f_rel}: {type(exc).__name__}: {exc}")
        else:
            f_status = "would_remove"
        if f_status in {"removed", "would_remove"}:
            summary["totals"]["reclaimed_bytes"] += f_bytes
        summary["frozen_dirs"].append(
            {"path": f_rel, "status": f_status, "reclaimed_bytes": f_bytes}
        )


def _prune_date_dir(date_dir: Path, ctx: _PruneContext) -> None:
    parsed_date = parse_date_dir(date_dir.name)
    if parsed_date is None:
        return
    if (ctx.as_of_date - parsed_date).days < ctx.opts.keep_days:
        ctx.summary["retained_dates"].append(date_dir.name)
        return
    ctx.summary["expired_dates"].append(date_dir.name)
    blocks_frozen = False
    pending_frozen: list[Path] = []
    for child in sorted(date_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name.startswith("_frozen_selection"):
            pending_frozen.append(child)
            continue
        if _prune_run_dir(child, date_dir.name, ctx):
            blocks_frozen = True
    if not ctx.opts.backend_only and not blocks_frozen:
        _prune_frozen_dirs(pending_frozen, date_dir.name, apply=ctx.opts.apply, summary=ctx.summary)


def prune_reports_root(
    reports_root: Path | str,
    *,
    keep_days: int = 7,
    apply: bool = False,
    skip_backend: bool = False,
    options: PruneOptions | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Plan or execute retention cleanup across dated directories under ``reports_root``."""
    opts = (
        options
        if options is not None
        else PruneOptions(keep_days=keep_days, apply=apply, skip_backend=skip_backend, **kwargs)
    )
    if (
        isinstance(opts.keep_days, bool)
        or not isinstance(opts.keep_days, int)
        or opts.keep_days < 1
    ):
        raise ValueError(f"keep_days must be an integer >= 1, got {opts.keep_days!r}")
    if opts.skip_backend and opts.backend_only:
        raise ValueError("--skip-backend and --backend-only cannot be used together")

    root = Path(reports_root).resolve()
    as_of_date = resolve_as_of(opts.as_of)
    summary: dict[str, Any] = {
        "schema_version": 1,
        "mode": "apply" if opts.apply else "dry_run",
        "reports_root": str(root),
        "as_of_date": as_of_date.isoformat(),
        "keep_days": opts.keep_days,
        "cutoff_date": (as_of_date - timedelta(days=opts.keep_days)).isoformat(),
        "retained_dates": [],
        "expired_dates": [],
        "runs": [],
        "frozen_dirs": [],
        "totals": {
            "runs_inspected": 0,
            "runs_pruned": 0,
            "runs_skipped": 0,
            "stores_eligible": 0,
            "stores_deleted": 0,
            "stores_skipped_active": 0,
            "stores_failed": 0,
            "reclaimed_bytes": 0,
        },
        "errors": [],
    }
    if not root.is_dir():
        return summary

    with ExitStack() as stack:
        if opts.apply and opts.acquire_lock:
            lock_path = root / ".daily-suite.lock"
            lock_handle = stack.enter_context(lock_path.open("a", encoding="utf-8"))
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SystemExit(
                    f"Another daily suite run or prune is already active ({lock_path})"
                ) from exc
        else:
            stack.enter_context(nullcontext())

        ctx = _PruneContext(
            all_store_paths=discover_all_run_stores(root),
            opts=opts,
            as_of_date=as_of_date,
            summary=summary,
        )
        for date_dir in sorted(root.iterdir()):
            if date_dir.is_dir():
                _prune_date_dir(date_dir, ctx)
    return summary


def prune_canonical_worker_logs(
    reports_root: Path | str,
    *,
    keep_days: int = 3,
    apply: bool = False,
    as_of: str | date | None = None,
) -> dict[str, Any]:
    """Reclaim heavy ``canonical-worker/`` debug logs older than ``keep_days`` (default 3)."""
    if isinstance(keep_days, bool) or not isinstance(keep_days, int) or keep_days < 1:
        raise ValueError(f"keep_days must be an integer >= 1, got {keep_days!r}")
    root = Path(reports_root).resolve()
    as_of_date = resolve_as_of(as_of)
    result: dict[str, Any] = {
        "schema_version": 1,
        "mode": "apply" if apply else "dry_run",
        "reports_root": str(root),
        "as_of_date": as_of_date.isoformat(),
        "keep_days": keep_days,
        "cutoff_date": (as_of_date - timedelta(days=keep_days)).isoformat(),
        "entries": [],
        "reclaimed_bytes": 0,
        "errors": [],
    }
    if not root.is_dir():
        return result

    for date_dir in sorted(root.iterdir()):
        if not date_dir.is_dir():
            continue
        parsed_date = parse_date_dir(date_dir.name)
        if parsed_date is None or (as_of_date - parsed_date).days < keep_days:
            continue
        for child in sorted(date_dir.iterdir()):
            worker_dir = child / "canonical-worker"
            if not child.is_dir() or not worker_dir.is_dir():
                continue
            rel = f"{date_dir.name}/{child.name}/canonical-worker"
            if not has_valid_report(child):
                result["entries"].append(
                    {
                        "path": rel,
                        "status": "skipped",
                        "reason": "missing_or_corrupt_report",
                        "reclaimed_bytes": 0,
                    }
                )
                continue
            size = dir_size_bytes(worker_dir)
            if apply:
                try:
                    shutil.rmtree(worker_dir)
                    status = "removed"
                except OSError as exc:
                    status = "error"
                    result["errors"].append(f"{rel}: {type(exc).__name__}: {exc}")
            else:
                status = "would_remove"
            if status in {"removed", "would_remove"}:
                result["reclaimed_bytes"] += size
            result["entries"].append({"path": rel, "status": status, "reclaimed_bytes": size})
    return result


def check_disk_watermark(
    path: Path | str,
    *,
    warn_pct: float = 85.0,
    block_pct: float = 92.0,
) -> dict[str, Any]:
    """Check disk usage against warning/blocking percentage thresholds."""
    if not (0.0 < warn_pct < block_pct <= 100.0):
        raise ValueError(
            f"Expected 0 < warn_pct < block_pct <= 100, got warn={warn_pct}, block={block_pct}"
        )
    target = Path(path).resolve()
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    used_pct = round((usage.used / usage.total) * 100.0, 2) if usage.total > 0 else 0.0
    status = "block" if used_pct >= block_pct else ("warn" if used_pct >= warn_pct else "ok")
    return {
        "path": str(target),
        "probe_path": str(probe),
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "used_pct": used_pct,
        "warn_pct": warn_pct,
        "block_pct": block_pct,
        "status": status,
        "allow_launch": status != "block",
    }


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _load_pid_entries(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items: list[Any]
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        seq = raw.get("processes") if isinstance(raw.get("processes"), list) else raw.get("pids")
        items = seq if isinstance(seq, list) else []
    else:
        return []
    normalized: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, int) and not isinstance(item, bool):
            normalized.append({"pid": item})
        elif isinstance(item, dict) and isinstance(item.get("pid"), int):
            normalized.append(dict(item))
    return normalized


def reap_orphan_processes(pids_file: Path | str) -> list[int]:
    """Terminate orphaned processes registered in ``pids_file`` and prune dead entries."""
    path = Path(pids_file)
    entries = _load_pid_entries(path)
    if not entries:
        return []

    current_pid = os.getpid()
    reaped: list[int] = []
    retained: list[dict[str, Any]] = []
    for entry in entries:
        pid = int(entry.get("pid") or 0)
        owner_pid = entry.get("owner_pid")
        pgid = entry.get("pgid")
        if pid <= 0 or pid == current_pid or not _pid_exists(pid):
            continue
        owner_alive = (
            isinstance(owner_pid, int)
            and not isinstance(owner_pid, bool)
            and owner_pid > 0
            and _pid_exists(owner_pid)
        )
        if owner_alive:
            retained.append(entry)
            continue
        try:
            if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0:
                os.killpg(pgid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
            reaped.append(pid)
        except ProcessLookupError:
            continue
        except PermissionError:
            retained.append(entry)
            continue

    if path.is_file():
        atomic_write_json(path, {"schema_version": 1, "processes": retained}, mode=0o644)
    return reaped


__all__ = [
    "PRUNED_MANIFEST_NAME",
    "REPORT_HTML_NAME",
    "REPORT_JSON_NAME",
    "REPORT_MD_NAME",
    "PruneOptions",
    "check_disk_watermark",
    "prune_canonical_worker_logs",
    "prune_reports_root",
    "reap_orphan_processes",
]
