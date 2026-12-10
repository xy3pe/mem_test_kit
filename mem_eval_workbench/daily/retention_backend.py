"""Backend memory store (Redis/ES/Milvus) inspection and audited deletion helpers."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.engine.lifecycle import (
    MemoryStoreLifecycle,
    MemoryStoreLifecycleError,
    StoreBackendClients,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.backend_clients import open_memory_store_backends

_ACTIVE_RUN_STATUSES = frozenset({"pending", "running", "paused"})
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")
REPORT_JSON_NAME = "daily_eval_report.json"
REPORT_MD_NAME = "daily_eval_report.md"
REPORT_HTML_NAME = "daily_eval_report.html"
_REPORT_SECTIONS = (
    "1_test_subject",
    "2_config_group",
    "3_question_results_and_accuracy",
    "4_question_token_usage_by_stage",
    "5_question_duration_by_stage",
    "6_cache_hit_rate_stats",
)


def parse_date_dir(name: str) -> date | None:
    """Parse ``YYYY-MM-DD`` or ``YYYY-MM-DD_HH-MM-SS`` directory names into a date."""
    if not _DATE_DIR_RE.match(name):
        return None
    try:
        return date.fromisoformat(name[:10])
    except ValueError:
        return None


def resolve_as_of(as_of: str | date | None) -> date:
    """Resolve an ``as_of`` reference date, defaulting to today in Shanghai timezone."""
    if as_of is None:
        return datetime.now(SHANGHAI_TZ).date()
    if isinstance(as_of, datetime):
        return as_of.date()
    if isinstance(as_of, date):
        return as_of
    raw = str(as_of).strip()
    if not _DATE_DIR_RE.match(raw):
        raise ValueError(f"Invalid as_of date {as_of!r}")
    return date.fromisoformat(raw[:10])


def dir_size_bytes(path: Path) -> int:
    """Compute recursive size in bytes of a file or directory (ignoring symlinks)."""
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


def has_valid_report(run_dir: Path) -> bool:
    """Return True when ``run_dir`` contains non-empty MD/HTML reports and valid JSON sections."""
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
    return all(isinstance(doc.get(section), dict) for section in _REPORT_SECTIONS)


def discover_all_run_stores(reports_root: Path) -> list[Path]:
    """Discover all ``runtime/run_store.sqlite3`` databases across dated report directories."""
    found: list[Path] = []
    if not reports_root.is_dir():
        return found
    for date_dir in sorted(reports_root.iterdir()):
        if not date_dir.is_dir() or parse_date_dir(date_dir.name) is None:
            continue
        for child in sorted(date_dir.iterdir()):
            db_path = child / "runtime" / "run_store.sqlite3"
            if child.is_dir() and db_path.is_file():
                found.append(db_path.resolve())
    return found


def empty_backend_result(*, has_run_store: bool, safe_to_remove_runtime: bool) -> dict[str, Any]:
    """Create a zero-initialized backend inspection summary mapping."""
    return {
        "has_run_store": has_run_store,
        "stores_total": 0,
        "stores_already_deleted": 0,
        "stores_eligible": 0,
        "stores_deleted": 0,
        "stores_skipped_active": 0,
        "stores_failed": 0,
        "deleted_store_ids": [],
        "errors": [],
        "safe_to_remove_runtime": safe_to_remove_runtime,
    }


def _is_ephemeral_destroyed(run_dir: Path) -> bool:
    run_spec_path = run_dir / "run-spec.json"
    if not run_spec_path.is_file():
        return False
    try:
        spec_doc = json.loads(run_spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(spec_doc, Mapping) and spec_doc.get("ephemeral_backend_destroyed") is True


def _delete_single_store(
    lifecycle: MemoryStoreLifecycle,
    alloc: Any,
    *,
    consumer_stores: list[RunStore],
    backend_factory: Callable[[Any], Any],
    result: dict[str, Any],
) -> None:
    try:
        with backend_factory(alloc) as backends:
            clients = StoreBackendClients(
                redis_client=backends.redis_client,
                elasticsearch_client=backends.elasticsearch_client,
                milvus_client=backends.milvus_client,
            )
            del_res = lifecycle.delete(alloc, clients, consumer_stores=consumer_stores)
        if isinstance(del_res, Mapping) and del_res.get("ok") is True:
            result["stores_deleted"] += 1
            result["deleted_store_ids"].append(alloc.memory_store_id)
            return
        result["stores_failed"] += 1
        result["safe_to_remove_runtime"] = False
        raw_backends = del_res.get("backends", {}) if isinstance(del_res, Mapping) else {}
        failed_backends = {
            k: v for k, v in raw_backends.items() if isinstance(v, Mapping) and not v.get("ok")
        }
        result["errors"].append(
            f"{alloc.memory_store_id}: backend deletion incomplete: {failed_backends}"
        )
    except MemoryStoreLifecycleError as exc:
        result["stores_skipped_active"] += 1
        result["safe_to_remove_runtime"] = False
        result["errors"].append(f"{alloc.memory_store_id}: {exc}")
    except Exception as exc:  # noqa: BLE001
        result["stores_failed"] += 1
        result["safe_to_remove_runtime"] = False
        result["errors"].append(f"{alloc.memory_store_id}: {type(exc).__name__}: {exc}")


def inspect_and_prune_backend(
    run_dir: Path,
    *,
    all_store_paths: list[Path],
    apply: bool,
    backend_factory: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Inspect or delete Redis/ES/Milvus memory stores recorded in ``run_dir``."""
    db_path = (run_dir / "runtime" / "run_store.sqlite3").resolve()
    result = empty_backend_result(has_run_store=db_path.is_file(), safe_to_remove_runtime=True)
    if not db_path.is_file():
        return result
    if _is_ephemeral_destroyed(run_dir):
        result["ephemeral_backend_already_destroyed"] = True
        return result

    factory = backend_factory or open_memory_store_backends
    try:
        owner_store = RunStore(db_path, read_only=not apply)
        runs = owner_store.list_runs()
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"unreadable run_store: {type(exc).__name__}: {exc}")
        result["safe_to_remove_runtime"] = False
        return result

    consumer_stores: list[RunStore] = []
    for other_db in all_store_paths:
        if other_db == db_path:
            continue
        try:
            consumer_stores.append(RunStore(other_db, read_only=True))
        except Exception:  # noqa: BLE001
            continue

    lifecycle = MemoryStoreLifecycle(owner_store, ArtifactStore(run_dir / "artifacts"))
    stores_to_check = [owner_store, *consumer_stores]

    for run_record in runs:
        for rec in lifecycle.list_records(run_record.run_id):
            result["stores_total"] += 1
            if rec.deletion_state == "deleted":
                result["stores_already_deleted"] += 1
                continue
            alloc = rec.allocation
            lease_res = f"memory_store:{alloc.memory_store_id}"
            owner_active = run_record.status in _ACTIVE_RUN_STATUSES
            has_refs = any(
                bool(store.active_memory_store_references(alloc.memory_store_id))
                or store.has_active_lease(lease_res)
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
            _delete_single_store(
                lifecycle,
                alloc,
                consumer_stores=consumer_stores,
                backend_factory=factory,
                result=result,
            )
    return result


__all__ = [
    "REPORT_HTML_NAME",
    "REPORT_JSON_NAME",
    "REPORT_MD_NAME",
    "dir_size_bytes",
    "discover_all_run_stores",
    "empty_backend_result",
    "has_valid_report",
    "inspect_and_prune_backend",
    "parse_date_dir",
    "resolve_as_of",
]
