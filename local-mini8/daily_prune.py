"""Retention and backend/disk cleanup for append-only daily evaluation reports.

Safely reclaims expired Redis / Elasticsearch / Milvus memory stores (via
``MemoryStoreLifecycle.delete`` with active consumer store inspection) and
heavy runtime/worker intermediates while preserving all canonical reports
(``daily_eval_report.{json,md,html}``, ``daily-summary.*``, ``daily-trend.*``).

Dry-run by default: nothing is deleted unless ``apply=True`` (``--apply``).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
from contextlib import ExitStack, nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
TEMPLATE_DIR = REPO_ROOT / "template"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")

REPORT_JSON_NAME = "daily_eval_report.json"
REPORT_MD_NAME = "daily_eval_report.md"
REPORT_HTML_NAME = "daily_eval_report.html"
PRUNED_MANIFEST_NAME = "pruned-manifest.json"

# Heavy relative paths inside a per-subject run directory that can be reclaimed
# once daily_eval_report.* exists and any backend memory stores are deleted.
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
_ACTIVE_RUN_STATUSES = frozenset({"pending", "running", "paused"})


def _ensure_template_on_path() -> None:
    kit = Path(os.environ.get("MINI8_KIT", str(REPO_ROOT))).resolve()
    candidates = [str(kit / "template"), str(TEMPLATE_DIR)]
    for candidate in candidates:
        if Path(candidate).is_dir() and candidate not in sys.path:
            sys.path.insert(0, candidate)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _today_shanghai() -> date:
    return datetime.now(SHANGHAI_TZ).date()


def _parse_date_dir(name: str) -> date | None:
    if not _DATE_DIR_RE.match(name):
        return None
    try:
        return date.fromisoformat(name[:10])
    except ValueError:
        return None


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                continue
    return total


def _has_valid_report(run_dir: Path) -> bool:
    json_path = run_dir / REPORT_JSON_NAME
    md_path = run_dir / REPORT_MD_NAME
    html_path = run_dir / REPORT_HTML_NAME
    if not (json_path.is_file() and md_path.is_file() and html_path.is_file()):
        return False
    try:
        if md_path.stat().st_size == 0 or html_path.stat().st_size == 0:
            return False
        doc = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    return all(
        isinstance(doc.get(section), dict)
        for section in (
            "1_test_subject",
            "2_config_group",
            "3_question_results_and_accuracy",
            "4_question_token_usage_by_stage",
            "5_question_duration_by_stage",
            "6_cache_hit_rate_stats",
        )
    )


def _discover_all_run_stores(reports_root: Path) -> list[Path]:
    found: list[Path] = []
    if not reports_root.is_dir():
        return found
    for date_dir in sorted(reports_root.iterdir()):
        if not date_dir.is_dir() or _parse_date_dir(date_dir.name) is None:
            continue
        for child in sorted(date_dir.iterdir()):
            if not child.is_dir():
                continue
            db_path = child / "runtime" / "run_store.sqlite3"
            if db_path.is_file():
                found.append(db_path.resolve())
    return found


def _collect_reclaimable_disk_paths(
    run_dir: Path, *, include_runtime: bool
) -> list[Path]:
    targets: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        resolved = p.resolve()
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


def _inspect_and_prune_backend(
    run_dir: Path,
    *,
    all_store_paths: list[Path],
    apply: bool,
    backend_factory: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Inspect or delete Redis/ES/Milvus memory stores recorded in ``run_dir``."""
    db_path = (run_dir / "runtime" / "run_store.sqlite3").resolve()
    result: dict[str, Any] = {
        "has_run_store": db_path.is_file(),
        "stores_total": 0,
        "stores_already_deleted": 0,
        "stores_eligible": 0,
        "stores_deleted": 0,
        "stores_skipped_active": 0,
        "stores_failed": 0,
        "deleted_store_ids": [],
        "errors": [],
        "safe_to_remove_runtime": True,
    }
    if not db_path.is_file():
        return result

    run_spec_path = run_dir / "run-spec.json"
    if run_spec_path.is_file():
        try:
            spec_doc = json.loads(run_spec_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            spec_doc = {}
        if isinstance(spec_doc, Mapping) and spec_doc.get(
            "ephemeral_backend_destroyed"
        ) is True:
            result["ephemeral_backend_already_destroyed"] = True
            return result

    _ensure_template_on_path()
    from evaluation.control.memory_store_lifecycle import (
        MemoryStoreLifecycle,
        MemoryStoreLifecycleError,
    )
    from evaluation.storage.artifact_store import ArtifactStore
    from evaluation.storage.run_store import RunStore

    if backend_factory is None:
        from evaluation.sut.backend_clients import open_memory_store_backends

        backend_factory = open_memory_store_backends

    try:
        owner_store = RunStore(db_path, read_only=not apply)
        runs = owner_store.list_runs()
    except Exception as exc:
        result["errors"].append(f"unreadable run_store: {type(exc).__name__}: {exc}")
        result["safe_to_remove_runtime"] = False
        return result

    consumer_stores: list[Any] = []
    for other_db in all_store_paths:
        if other_db == db_path:
            continue
        try:
            consumer_stores.append(RunStore(other_db, read_only=True))
        except Exception:
            continue

    lifecycle = MemoryStoreLifecycle(owner_store, ArtifactStore(run_dir / "artifacts"))
    stores_to_check = [owner_store, *consumer_stores]

    for run_record in runs:
        records = lifecycle.list_records(run_record.run_id)
        for rec in records:
            result["stores_total"] += 1
            if rec.deletion_state == "deleted":
                result["stores_already_deleted"] += 1
                continue
            alloc = rec.allocation
            lease_resource = f"memory_store:{alloc.memory_store_id}"
            owner_active = run_record.status in _ACTIVE_RUN_STATUSES
            has_refs = any(
                bool(store.active_memory_store_references(alloc.memory_store_id))
                or store.has_active_lease(lease_resource)
                for store in stores_to_check
            )
            if owner_active or has_refs:
                result["stores_skipped_active"] += 1
                result["safe_to_remove_runtime"] = False
                continue

            result["stores_eligible"] += 1
            if not apply:
                result["deleted_store_ids"].append(alloc.memory_store_id)
                continue

            try:
                with backend_factory(alloc) as backends:
                    del_res = lifecycle.delete(
                        alloc,
                        redis_client=backends.redis_client,
                        elasticsearch_client=backends.elasticsearch_client,
                        milvus_client=backends.milvus_client,
                        consumer_stores=consumer_stores,
                    )
                if isinstance(del_res, Mapping) and del_res.get("ok") is True:
                    result["stores_deleted"] += 1
                    result["deleted_store_ids"].append(alloc.memory_store_id)
                else:
                    result["stores_failed"] += 1
                    result["safe_to_remove_runtime"] = False
                    failed_backends = {
                        k: v
                        for k, v in (
                            del_res.get("backends", {})
                            if isinstance(del_res, Mapping)
                            else {}
                        ).items()
                        if isinstance(v, Mapping) and not v.get("ok")
                    }
                    result["errors"].append(
                        f"{alloc.memory_store_id}: backend deletion incomplete: {failed_backends}"
                    )
            except MemoryStoreLifecycleError as exc:
                result["stores_skipped_active"] += 1
                result["safe_to_remove_runtime"] = False
                result["errors"].append(f"{alloc.memory_store_id}: {exc}")
            except Exception as exc:
                result["stores_failed"] += 1
                result["safe_to_remove_runtime"] = False
                result["errors"].append(
                    f"{alloc.memory_store_id}: {type(exc).__name__}: {exc}"
                )

    return result


def prune_reports_root(
    reports_root: str | Path,
    *,
    keep_days: int = 7,
    apply: bool = False,
    as_of: str | date | None = None,
    skip_backend: bool = False,
    backend_only: bool = False,
    include_unreported: bool = False,
    acquire_lock: bool = True,
    backend_factory: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Plan or execute retention cleanup across dated directories under ``reports_root``."""
    if isinstance(keep_days, bool) or not isinstance(keep_days, int) or keep_days < 1:
        raise ValueError(f"keep_days must be an integer >= 1, got {keep_days!r}")
    if skip_backend and backend_only:
        raise ValueError("--skip-backend and --backend-only cannot be used together")

    root = Path(reports_root).resolve()
    if as_of is None:
        as_of_date = _today_shanghai()
    elif isinstance(as_of, date):
        as_of_date = as_of
    else:
        raw_as_of = str(as_of).strip()
        if not _DATE_DIR_RE.match(raw_as_of):
            raise ValueError(f"Invalid as_of date {as_of!r}")
        as_of_date = date.fromisoformat(raw_as_of[:10])
    cutoff_date = as_of_date - timedelta(days=keep_days)

    summary: dict[str, Any] = {
        "schema_version": 1,
        "mode": "apply" if apply else "dry_run",
        "reports_root": str(root),
        "as_of_date": as_of_date.isoformat(),
        "keep_days": keep_days,
        "cutoff_date": cutoff_date.isoformat(),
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
        if apply and acquire_lock:
            lock_path = root / ".daily-suite.lock"
            lock_handle = stack.enter_context(lock_path.open("a"))
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(
                    f"Another daily suite run or prune is already active ({lock_path})"
                )
        else:
            stack.enter_context(nullcontext())

        all_store_paths = _discover_all_run_stores(root)

        for date_dir in sorted(root.iterdir()):
            if not date_dir.is_dir():
                continue
            parsed_date = _parse_date_dir(date_dir.name)
            if parsed_date is None:
                continue
            age_days = (as_of_date - parsed_date).days
            if age_days < keep_days:
                summary["retained_dates"].append(date_dir.name)
                continue

            summary["expired_dates"].append(date_dir.name)
            date_unreported_blocks_frozen = False
            pending_frozen_dirs: list[Path] = []

            for child in sorted(date_dir.iterdir()):
                if not child.is_dir():
                    continue
                if child.name.startswith("."):
                    continue
                if child.name.startswith("_frozen_selection"):
                    pending_frozen_dirs.append(child)
                    continue

                summary["totals"]["runs_inspected"] += 1
                rel_dir = f"{date_dir.name}/{child.name}"
                has_report = _has_valid_report(child)
                if not has_report and not include_unreported:
                    date_unreported_blocks_frozen = True
                    summary["totals"]["runs_skipped"] += 1
                    summary["runs"].append(
                        {
                            "run_dir": rel_dir,
                            "status": "skipped",
                            "reason": "missing_or_corrupt_report",
                            "reclaimed_bytes": 0,
                        }
                    )
                    continue

                if skip_backend:
                    db_exists = (child / "runtime" / "run_store.sqlite3").is_file()
                    backend_res = {
                        "has_run_store": db_exists,
                        "stores_total": 0,
                        "stores_already_deleted": 0,
                        "stores_eligible": 0,
                        "stores_deleted": 0,
                        "stores_skipped_active": 0,
                        "stores_failed": 0,
                        "deleted_store_ids": [],
                        "errors": [],
                        # Never delete run_store.sqlite3 when backend cleanup was skipped!
                        "safe_to_remove_runtime": not db_exists,
                    }
                else:
                    backend_res = _inspect_and_prune_backend(
                        child,
                        all_store_paths=all_store_paths,
                        apply=apply,
                        backend_factory=backend_factory,
                    )

                summary["totals"]["stores_eligible"] += backend_res["stores_eligible"]
                summary["totals"]["stores_deleted"] += backend_res["stores_deleted"]
                summary["totals"]["stores_skipped_active"] += backend_res[
                    "stores_skipped_active"
                ]
                summary["totals"]["stores_failed"] += backend_res["stores_failed"]
                if backend_res["errors"]:
                    summary["errors"].extend(
                        f"{rel_dir}: {err}" for err in backend_res["errors"]
                    )

                reclaimable_paths: list[Path] = []
                if not backend_only:
                    reclaimable_paths = _collect_reclaimable_disk_paths(
                        child,
                        include_runtime=bool(backend_res["safe_to_remove_runtime"]),
                    )
                reclaim_bytes = sum(_dir_size_bytes(p) for p in reclaimable_paths)
                removed_rel: list[str] = []

                if apply and reclaimable_paths:
                    for target_path in reclaimable_paths:
                        rel_part = str(target_path.relative_to(child.resolve()))
                        try:
                            if target_path.is_dir() and not target_path.is_symlink():
                                shutil.rmtree(target_path)
                            else:
                                target_path.unlink(missing_ok=True)
                            removed_rel.append(rel_part)
                        except OSError as exc:
                            summary["errors"].append(
                                f"{rel_dir}/{rel_part}: {type(exc).__name__}: {exc}"
                            )
                elif not apply:
                    removed_rel = [
                        str(p.relative_to(child.resolve())) for p in reclaimable_paths
                    ]

                did_work = bool(
                    removed_rel
                    or backend_res["stores_deleted"]
                    or (not apply and backend_res["stores_eligible"])
                )
                if did_work:
                    summary["totals"]["runs_pruned"] += 1
                    summary["totals"]["reclaimed_bytes"] += reclaim_bytes
                    if apply:
                        _atomic_write_json(
                            child / PRUNED_MANIFEST_NAME,
                            {
                                "schema_version": 1,
                                "pruned_at": datetime.now(SHANGHAI_TZ).isoformat(
                                    timespec="seconds"
                                ),
                                "keep_days": keep_days,
                                "as_of_date": as_of_date.isoformat(),
                                "deleted_store_ids": backend_res["deleted_store_ids"],
                                "removed_paths": removed_rel,
                                "reclaimed_bytes": reclaim_bytes,
                            },
                        )

                summary["runs"].append(
                    {
                        "run_dir": rel_dir,
                        "status": "pruned"
                        if (apply and did_work)
                        else ("would_prune" if did_work else "already_clean"),
                        "backend": {
                            "stores_eligible": backend_res["stores_eligible"],
                            "stores_deleted": backend_res["stores_deleted"],
                            "stores_skipped_active": backend_res[
                                "stores_skipped_active"
                            ],
                            "stores_failed": backend_res["stores_failed"],
                            "deleted_store_ids": backend_res["deleted_store_ids"],
                        },
                        "removed_paths": removed_rel,
                        "reclaimed_bytes": reclaim_bytes,
                    }
                )

            if not backend_only and not date_unreported_blocks_frozen:
                for frozen_dir in pending_frozen_dirs:
                    f_bytes = _dir_size_bytes(frozen_dir)
                    f_rel = f"{date_dir.name}/{frozen_dir.name}"
                    if apply:
                        try:
                            shutil.rmtree(frozen_dir)
                            f_status = "removed"
                        except OSError as exc:
                            f_status = "error"
                            summary["errors"].append(
                                f"{f_rel}: {type(exc).__name__}: {exc}"
                            )
                    else:
                        f_status = "would_remove"
                    if f_status in {"removed", "would_remove"}:
                        summary["totals"]["reclaimed_bytes"] += f_bytes
                    summary["frozen_dirs"].append(
                        {
                            "path": f_rel,
                            "status": f_status,
                            "reclaimed_bytes": f_bytes,
                        }
                    )

    return summary
