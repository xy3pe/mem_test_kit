"""Immutable history-store snapshot lookup, copy, publication, eviction, and reuse."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.timefmt import now_iso
from mem_eval.engine.lifecycle.history_store_snapshot import (
    CONSUMER_LOCK_FILENAME,
    DEFAULT_MAX_SNAPSHOTS,
    SNAPSHOT_MANIFEST_FILENAME,
    SNAPSHOT_SCHEMA_VERSION,
    HistoryStoreReusePolicy,
    HistoryStoreSnapshot,
    SnapshotLease,
    dir_size_bytes,
    history_build_filename,
    history_stores_root,
    snapshot_last_used_epoch,
    touch_last_used,
)
from mem_eval.storage.evaluation_jobs import EvaluationJobStore
from mem_eval.storage.run_store import RunStore


@dataclass(frozen=True)
class PublishSnapshotRequest:
    """Inputs and policy governing atomic publication of one history-store snapshot."""

    construction_fingerprint: str
    sut_commit: str
    backend_image: str
    source_run_id: str
    run_dir: Path
    backend_data_dir: Path
    expected_history_ids: Iterable[str]
    policy: HistoryStoreReusePolicy
    move_backend_data: bool = False


@dataclass(frozen=True)
class MaterializeReusedBuildsRequest:
    """Target run paths and job store for materializing reused history builds."""

    run_id: str
    experiment_root: Path
    artifact_root: Path
    job_store: Any
    source_by_history: Mapping[str, str]


def _validate_manifest_fields(
    manifest: Any,
    construction_fingerprint: str,
    sut_commit: str,
    backend_image: str,
    expected: list[str],
) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    if manifest.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError("unsupported snapshot schema_version")
    if manifest.get("construction_fingerprint") != construction_fingerprint:
        raise ValueError("fingerprint mismatch")
    if manifest.get("sut_commit") != sut_commit:
        raise ValueError("sut_commit mismatch")
    if manifest.get("backend_image") != backend_image:
        raise ValueError("backend_image mismatch")
    if not str(manifest.get("source_run_id") or "").strip():
        raise ValueError("missing source_run_id")
    stored_histories = {str(item) for item in (manifest.get("history_ids") or ())}
    if not set(expected).issubset(stored_histories):
        raise ValueError("missing expected histories")
    return manifest


def _release_lock_handle(lock_handle: Any) -> None:
    with suppress(OSError):
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    with suppress(OSError):
        lock_handle.close()


def lookup_snapshot(
    cache_dir: str | Path,
    construction_fingerprint: str,
    *,
    sut_commit: str,
    backend_image: str,
    expected_history_ids: Iterable[str],
) -> SnapshotLease | None:
    """Validate and lease a sealed history-store snapshot; returns None on miss or mismatch."""
    expected = sorted({str(hid) for hid in expected_history_ids if str(hid)})
    if not expected or not construction_fingerprint:
        return None
    snapshot_dir = history_stores_root(cache_dir) / construction_fingerprint
    manifest_path = snapshot_dir / SNAPSHOT_MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None

    lock_path = snapshot_dir / CONSUMER_LOCK_FILENAME
    try:
        lock_handle = lock_path.open("a+")
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_SH)
    except OSError:
        return None

    try:
        if not manifest_path.is_file():
            raise ValueError("manifest vanished")
        manifest = _validate_manifest_fields(
            json.loads(manifest_path.read_text(encoding="utf-8")),
            construction_fingerprint,
            sut_commit,
            backend_image,
            expected,
        )
        snapshot = HistoryStoreSnapshot(
            fingerprint=construction_fingerprint,
            snapshot_dir=snapshot_dir,
            manifest=manifest,
        )
        if not snapshot.backend_data_dir.is_dir():
            raise ValueError("missing backend-data directory")
        if not snapshot.history_builds_dir.is_dir():
            raise ValueError("missing history_builds directory")
        for hid in expected:
            if not (snapshot.history_builds_dir / history_build_filename(hid)).is_file():
                raise ValueError(f"missing history build artifact for {hid}")
        touch_last_used(snapshot_dir)
        return SnapshotLease(snapshot, lock_handle)
    except (OSError, ValueError, KeyError, TypeError):
        _release_lock_handle(lock_handle)
        return None


def copy_snapshot_backend_data(snapshot: HistoryStoreSnapshot, dest_dir: Path) -> Path:
    """Copy sealed backend-data into an isolated per-run directory without mutating snapshot."""
    src = snapshot.backend_data_dir
    if not src.is_dir():
        raise FileNotFoundError(f"Snapshot backend-data missing: {src}")
    dest = Path(dest_dir).resolve()
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Try copy-on-write clone first (XFS/Btrfs/APFS), preserving UID/permissions on Linux.
    if sys.platform == "linux":
        commands = (
            ["cp", "-a", "--reflink=auto", str(src), str(dest)],
            ["cp", "-a", str(src), str(dest)],
        )
    elif sys.platform == "darwin":
        commands = (["cp", "-cR", str(src), str(dest)],)
    else:
        commands = ()
    for cp_cmd in commands:
        proc = subprocess.run(cp_cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return dest
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(src, dest, symlinks=True)
    return dest


def evict_lru_snapshots(
    cache_dir: str | Path,
    *,
    max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
    protect_fingerprints: Iterable[str] = (),
) -> list[str]:
    """Evict oldest unused snapshots beyond ``max_snapshots``, respecting consumer locks."""
    root = history_stores_root(cache_dir)
    if not root.is_dir():
        return []
    protected = {str(fp) for fp in protect_fingerprints if str(fp)}
    candidates: list[tuple[float, Path]] = []
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if not (child / SNAPSHOT_MANIFEST_FILENAME).is_file():
            continue
        candidates.append((snapshot_last_used_epoch(child), child))
    candidates.sort(key=lambda item: item[0], reverse=True)
    if len(candidates) <= max_snapshots:
        return []
    evicted: list[str] = []
    for _, snap_dir in candidates[max_snapshots:]:
        if snap_dir.name in protected:
            continue
        if _try_evict_snapshot_dir(snap_dir):
            evicted.append(snap_dir.name)
    return evicted


def _try_evict_snapshot_dir(snap_dir: Path) -> bool:
    lock_path = snap_dir / CONSUMER_LOCK_FILENAME
    try:
        handle = lock_path.open("a+")
    except OSError:
        return False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        shutil.rmtree(snap_dir, ignore_errors=True)
        return True
    finally:
        _release_lock_handle(handle)


def _verify_run_store_histories(
    run_dir: Path,
    source_run_id: str,
    expected: list[str],
) -> tuple[bool, dict[str, str]]:
    run_store_path = run_dir / "runtime" / "run_store.sqlite3"
    if not run_store_path.is_file():
        return True, {}
    store = EvaluationJobStore(RunStore(run_store_path, read_only=True), read_only=True)
    hist_jobs = [job for job in store.list_jobs(source_run_id) if job.kind == "history_build"]
    succeeded_ids = {job.history_id for job in hist_jobs if job.status == "succeeded"}
    if not hist_jobs or any(job.status != "succeeded" for job in hist_jobs):
        return False, {}
    if not set(expected).issubset(succeeded_ids):
        return False, {}
    return True, {job.history_id: job.job_id for job in hist_jobs}


def _has_disk_headroom(
    stores_root: Path,
    backend_data_dir: Path,
    policy: HistoryStoreReusePolicy,
    *,
    move_backend_data: bool,
) -> bool:
    usage = shutil.disk_usage(stores_root)
    free_gb = usage.free / (1024.0**3)
    required_extra_bytes = 0 if move_backend_data else dir_size_bytes(backend_data_dir)
    projected_free_gb = (usage.free - required_extra_bytes) / (1024.0**3)
    return free_gb >= policy.min_free_gb and projected_free_gb >= policy.min_free_gb


def _copy_history_files(src_dir: Path, dest_dir: Path, expected: list[str]) -> None:
    if not src_dir.is_dir():
        return
    dest_dir.mkdir(parents=True, exist_ok=True)
    for hid in expected:
        fname = history_build_filename(hid)
        if (src_dir / fname).is_file():
            shutil.copy2(src_dir / fname, dest_dir / fname)


def _populate_staging_dir(
    staging_dir: Path,
    request: PublishSnapshotRequest,
    expected: list[str],
    job_id_by_history: Mapping[str, str],
) -> None:
    dest_backend = staging_dir / "backend-data"
    if request.move_backend_data:
        try:
            os.replace(request.backend_data_dir, dest_backend)
        except OSError:
            shutil.copytree(request.backend_data_dir, dest_backend, symlinks=True)
    else:
        shutil.copytree(request.backend_data_dir, dest_backend, symlinks=True)

    run_dir = Path(request.run_dir)
    _copy_history_files(
        run_dir / "artifacts" / "canonical" / "history-builds",
        staging_dir / "history_builds",
        expected,
    )
    _copy_history_files(
        run_dir / "artifacts" / "canonical" / "history-query-indexes",
        staging_dir / "query_index",
        expected,
    )
    src_worker_builds = run_dir / "canonical-worker" / "history_build"
    if src_worker_builds.is_dir():
        dest_metrics = staging_dir / "add_metrics"
        dest_metrics.mkdir(parents=True, exist_ok=True)
        for hid in expected:
            jid = job_id_by_history.get(hid)
            if jid and (src_worker_builds / jid / "add_metrics.json").is_file():
                shutil.copy2(
                    src_worker_builds / jid / "add_metrics.json",
                    dest_metrics / history_build_filename(hid),
                )


def publish_snapshot(
    cache_dir: str | Path,
    request: PublishSnapshotRequest,
) -> Path | None:
    """Atomically publish a clean history-store snapshot if all histories succeeded."""
    if not request.policy.allow_write or not request.construction_fingerprint:
        return None
    expected = sorted({str(hid) for hid in request.expected_history_ids if str(hid)})
    if not expected or not request.backend_data_dir.is_dir():
        return None

    run_dir = Path(request.run_dir)
    artifact_builds_dir = run_dir / "artifacts" / "canonical" / "history-builds"
    if not artifact_builds_dir.is_dir():
        return None
    if any(not (artifact_builds_dir / history_build_filename(hid)).is_file() for hid in expected):
        return None

    ok_histories, job_id_by_history = _verify_run_store_histories(
        run_dir, request.source_run_id, expected
    )
    if not ok_histories:
        return None

    stores_root = history_stores_root(cache_dir)
    stores_root.mkdir(parents=True, exist_ok=True)
    target_dir = stores_root / request.construction_fingerprint
    if (target_dir / SNAPSHOT_MANIFEST_FILENAME).is_file():
        touch_last_used(target_dir)
        return target_dir
    if not _has_disk_headroom(
        stores_root,
        request.backend_data_dir,
        request.policy,
        move_backend_data=request.move_backend_data,
    ):
        return None

    staging_dir = (
        stores_root / f".staging-{request.construction_fingerprint[:12]}-{uuid.uuid4().hex[:8]}"
    )
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        _populate_staging_dir(staging_dir, request, expected, job_id_by_history)
        manifest = {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "construction_fingerprint": request.construction_fingerprint,
            "sut_commit": request.sut_commit,
            "backend_image": request.backend_image,
            "source_run_id": request.source_run_id,
            "history_ids": expected,
            "backend_data_rel": "backend-data",
            "history_builds_rel": "history_builds",
            "query_index_rel": "query_index",
            "created_at": now_iso(utc=True),
            "size_bytes": dir_size_bytes(staging_dir),
        }
        atomic_write_json(staging_dir / SNAPSHOT_MANIFEST_FILENAME, manifest, sort_keys=True)
        try:
            os.replace(staging_dir, target_dir)
        except OSError:
            if (target_dir / SNAPSHOT_MANIFEST_FILENAME).is_file():
                shutil.rmtree(staging_dir, ignore_errors=True)
                touch_last_used(target_dir)
                return target_dir
            raise
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    touch_last_used(target_dir)
    evict_lru_snapshots(
        cache_dir,
        max_snapshots=request.policy.max_snapshots,
        protect_fingerprints=(request.construction_fingerprint,),
    )
    return target_dir


def _load_inherited_add_metrics(
    snapshot: HistoryStoreSnapshot,
    fname: str,
) -> dict[str, Any]:
    inherited: dict[str, Any] = {
        "source_run_id": snapshot.source_run_id,
        "wall_ms": 0.0,
        "turns": [],
    }
    src_am = snapshot.snapshot_dir / "add_metrics" / fname
    if not src_am.is_file():
        return inherited
    with suppress(OSError, TypeError, ValueError):
        src_am_doc = json.loads(src_am.read_text(encoding="utf-8"))
        if isinstance(src_am_doc, dict):
            raw_wall = src_am_doc.get("wall_ms")
            inherited = {
                "source_run_id": snapshot.source_run_id,
                "wall_ms": float(raw_wall) if raw_wall is not None else 0.0,
                "turns": list(src_am_doc.get("turns") or []),
            }
    return inherited


def materialize_reused_history_builds(
    snapshot: HistoryStoreSnapshot,
    request: MaterializeReusedBuildsRequest,
) -> int:
    """Materialize sealed history-build artifacts and mark history_build jobs succeeded."""
    reused_at = now_iso(utc=True)
    all_jobs = request.job_store.list_jobs(request.run_id)
    jobs = [job for job in all_jobs if job.kind == "history_build"]
    if not jobs:
        return 0
    builds_out = request.artifact_root / "canonical" / "history-builds"
    builds_out.mkdir(parents=True, exist_ok=True)
    qindex_out = request.artifact_root / "canonical" / "history-query-indexes"
    reused_count = 0
    for job in jobs:
        hid = job.history_id
        fname = history_build_filename(hid)
        src_build = snapshot.history_builds_dir / fname
        if not src_build.is_file():
            fp_prefix = snapshot.fingerprint[:12]
            raise ValueError(f"History store snapshot {fp_prefix} missing build artifact for {hid}")
        build_doc = json.loads(src_build.read_text(encoding="utf-8"))
        reuse_meta = {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "mode": "ephemeral_snapshot_readonly_reuse",
            "construction_fingerprint": snapshot.fingerprint,
            "source_run_id": snapshot.source_run_id,
            "sut_commit": snapshot.sut_commit,
            "reused_at": reused_at,
        }
        build_doc["build_mode"] = "ephemeral_snapshot_reuse"
        build_doc["reuse"] = reuse_meta
        atomic_write_json(builds_out / fname, build_doc, sort_keys=True)

        src_qindex = snapshot.query_index_dir / fname
        if src_qindex.is_file():
            qindex_out.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_qindex, qindex_out / fname)

        inherited_source = _load_inherited_add_metrics(snapshot, fname)
        worker_dir = request.experiment_root / "canonical-worker" / "history_build" / job.job_id
        worker_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            worker_dir / "add_metrics.json",
            {
                "history_id": hid,
                "source_id": str(request.source_by_history.get(hid) or ""),
                "status": "reused",
                "wall_ms": None,
                "turns": [],
                "usage": {},
                "inherited_source": inherited_source,
                "reuse": reuse_meta,
            },
            sort_keys=True,
        )
        atomic_write_json(
            worker_dir / "reuse.json",
            {"run_id": request.run_id, "history_id": hid, **reuse_meta},
            sort_keys=True,
        )
        if job.status != "succeeded":
            request.job_store.mark_history_reused_succeeded(request.run_id, hid)
        reused_count += 1
    return reused_count


__all__ = [
    "MaterializeReusedBuildsRequest",
    "PublishSnapshotRequest",
    "copy_snapshot_backend_data",
    "evict_lru_snapshots",
    "lookup_snapshot",
    "materialize_reused_history_builds",
    "publish_snapshot",
]
