"""Immutable history-store snapshot cache for ephemeral-docker read-only reuse (Phase 73)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from typing import Any, Iterable, Mapping
import uuid

from ..contracts.specs import canonical_sha256

SNAPSHOT_SCHEMA_VERSION = 1
HISTORY_STORES_SUBDIR = "history-stores"
SNAPSHOT_MANIFEST_FILENAME = "snapshot-manifest.json"
CONSUMER_LOCK_FILENAME = ".consumer.lock"
LAST_USED_FILENAME = ".last-used"
DEFAULT_MAX_SNAPSHOTS = 2
DEFAULT_MIN_FREE_GB = 10.0

_READ_PATH_SECTIONS = frozenset(
    {
        "retriever",
        "fuser",
        "reranker",
        "query_parser",
        "discloser",
        "recaller",
        "secondary_scorer",
    }
)
_READ_PATH_GLOBAL_EXACT = frozenset(
    {
        "rerank_enabled",
        "log_level",
        "evaluation_retrieval_pipeline",
        "schema_temporal_force_enabled",
    }
)
_READ_PATH_GLOBAL_PREFIXES = (
    "qa_llm_",
    "query_rewrite_llm_",
    "reranker_",
    "schema_temporal_auto_",
    "schema_temporal_source_",
    "evaluation_mcp_",
    "evaluation_kv_verify_tls",
    "evaluation_vector_verify_tls",
)
_DEPLOYMENT_KEY_SUFFIXES = (
    "_base_url",
    "_api_key",
    "_timeout",
    "_ssl_verify",
    "_deadline_seconds",
    "_attempt_timeout_seconds",
    "_backoff_seconds",
    "_max_attempts",
)
_STORE_DEPLOYMENT_PARAMS = frozenset({"url", "hosts", "uri", "index", "collection"})
_UNSUPPORTED_SNAPSHOT_STORE_TARGETS = frozenset(
    {"postgres", "pgvector", "opengauss", "sqlite", "shard_routed"}
)


@dataclass(frozen=True)
class HistoryStoreReusePolicy:
    mode: str  # "off" | "read-only" | "read-write"
    max_snapshots: int = DEFAULT_MAX_SNAPSHOTS
    min_free_gb: float = DEFAULT_MIN_FREE_GB

    @property
    def allow_read(self) -> bool:
        return self.mode in {"read-only", "read-write"}

    @property
    def allow_write(self) -> bool:
        return self.mode == "read-write"


@dataclass(frozen=True)
class HistoryStoreSnapshot:
    fingerprint: str
    snapshot_dir: Path
    manifest: Mapping[str, Any]

    @property
    def source_run_id(self) -> str:
        return str(self.manifest["source_run_id"])

    @property
    def sut_commit(self) -> str:
        return str(self.manifest["sut_commit"])

    @property
    def backend_image(self) -> str:
        return str(self.manifest["backend_image"])

    @property
    def backend_data_dir(self) -> Path:
        return self.snapshot_dir / str(self.manifest.get("backend_data_rel") or "backend-data")

    @property
    def history_builds_dir(self) -> Path:
        return self.snapshot_dir / str(self.manifest.get("history_builds_rel") or "history_builds")

    @property
    def query_index_dir(self) -> Path:
        return self.snapshot_dir / str(self.manifest.get("query_index_rel") or "query_index")


class SnapshotLease:
    """Shared flock lease preventing LRU eviction while a snapshot is being copied or read."""

    def __init__(self, snapshot: HistoryStoreSnapshot, lock_handle: Any) -> None:
        self.snapshot = snapshot
        self._handle = lock_handle
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._handle.close()
        except OSError:
            pass

    def __enter__(self) -> HistoryStoreSnapshot:
        return self.snapshot

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        "w", dir=path.parent, delete=False, encoding="utf-8"
    ) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        tmp_name = handle.name
    os.replace(tmp_name, path)


def _history_build_filename(history_id: str) -> str:
    return (
        canonical_sha256({"schema_version": 1, "history_id": history_id}) + ".json"
    )


def resolve_history_store_policy(
    *,
    raw_mode: str | None = None,
    cache_scope: str | None = None,
    llm_cache_mode: str | None = None,
    max_snapshots: int | str | None = None,
    min_free_gb: float | str | None = None,
) -> HistoryStoreReusePolicy:
    mode_text = (
        raw_mode
        if raw_mode is not None
        else os.getenv("MINI8_HISTORY_STORE_REUSE", "auto")
    ).strip().lower()
    if mode_text in {"", "auto"}:
        scope = (cache_scope or "").strip().lower()
        llm_mode = (llm_cache_mode or "").strip().lower()
        if scope == "isolated":
            resolved_mode = "off"
        elif scope == "shared_ro" or llm_mode == "read-only":
            resolved_mode = "read-only"
        elif scope == "shared" or llm_mode in {"", "read-write"}:
            resolved_mode = "read-write"
        else:
            resolved_mode = "off"
    elif mode_text in {"off", "0", "false", "disabled", "none"}:
        resolved_mode = "off"
    elif mode_text in {"read-only", "ro", "readonly"}:
        resolved_mode = "read-only"
    elif mode_text in {"read-write", "rw", "readwrite", "on", "1", "true"}:
        resolved_mode = "read-write"
    else:
        raise ValueError(
            f"Invalid MINI8_HISTORY_STORE_REUSE={mode_text!r}; "
            "expected auto, read-write, read-only, or off"
        )

    raw_max = (
        max_snapshots
        if max_snapshots is not None
        else os.getenv("MINI8_HISTORY_STORE_MAX_SNAPSHOTS", str(DEFAULT_MAX_SNAPSHOTS))
    )
    try:
        parsed_max = max(1, int(str(raw_max).strip()))
    except ValueError as exc:
        raise ValueError(f"Invalid MINI8_HISTORY_STORE_MAX_SNAPSHOTS={raw_max!r}") from exc

    raw_free = (
        min_free_gb
        if min_free_gb is not None
        else os.getenv("MINI8_HISTORY_STORE_MIN_FREE_GB", str(DEFAULT_MIN_FREE_GB))
    )
    try:
        parsed_free = max(0.0, float(str(raw_free).strip()))
    except ValueError as exc:
        raise ValueError(f"Invalid MINI8_HISTORY_STORE_MIN_FREE_GB={raw_free!r}") from exc

    return HistoryStoreReusePolicy(
        mode=resolved_mode,
        max_snapshots=parsed_max,
        min_free_gb=parsed_free,
    )


def is_construction_eligible_for_snapshot(
    memory_api: Mapping[str, Any],
    *,
    access_mode: str = "sdk",
) -> tuple[bool, str]:
    """Fail closed when construction relies on external DBs, MCP, or local disk stores."""
    if str(access_mode or "sdk").strip().lower() != "sdk":
        return False, f"unsupported access_mode={access_mode!r}"
    if memory_api.get("fs_store"):
        return False, "fs_store uses local filesystem outside /bench-data"
    for ns in ("kv_store", "fulltext_store", "entity_store", "vector_store", "graph_store"):
        section = memory_api.get(ns)
        if not isinstance(section, Mapping):
            continue
        for name, spec in section.items():
            target = spec if isinstance(spec, str) else (
                spec.get("target") if isinstance(spec, Mapping) else ""
            )
            if str(target or "").strip().lower() in _UNSUPPORTED_SNAPSHOT_STORE_TARGETS:
                return False, f"{ns}.{name} target={target!r} is not self-contained in /bench-data"
    return True, ""


def _strip_construction_memory_api(memory_api: Mapping[str, Any]) -> dict[str, Any]:
    """Project `memory_api` down to construction-only semantics (excluding retrieval/QA/deployment)."""
    doc = deepcopy(dict(memory_api))
    for section in _READ_PATH_SECTIONS:
        doc.pop(section, None)

    globals_ = doc.get("globals")
    if isinstance(globals_, dict):
        cleaned_globals = {}
        for key, value in globals_.items():
            if (
                key in _READ_PATH_GLOBAL_EXACT
                or key.startswith(_READ_PATH_GLOBAL_PREFIXES)
                or key.endswith(_DEPLOYMENT_KEY_SUFFIXES)
            ):
                continue
            cleaned_globals[key] = value
        doc["globals"] = cleaned_globals

    llm_ns = doc.get("llm")
    if isinstance(llm_ns, dict):
        cleaned_llm = {}
        for name, spec in llm_ns.items():
            if name == "rewrite":
                continue
            if isinstance(spec, dict):
                spec_copy = deepcopy(spec)
                params = spec_copy.get("params")
                if isinstance(params, dict):
                    spec_copy["params"] = {
                        k: v
                        for k, v in params.items()
                        if not k.endswith(_DEPLOYMENT_KEY_SUFFIXES)
                    }
                cleaned_llm[name] = spec_copy
            else:
                cleaned_llm[name] = spec
        doc["llm"] = cleaned_llm

    for ns in ("kv_store", "fulltext_store", "entity_store", "vector_store", "graph_store"):
        section = doc.get(ns)
        if not isinstance(section, dict):
            continue
        for name, spec in list(section.items()):
            if isinstance(spec, dict) and isinstance(spec.get("params"), dict):
                spec["params"] = {
                    k: v
                    for k, v in spec["params"].items()
                    if k not in _STORE_DEPLOYMENT_PARAMS
                    and not k.endswith(_DEPLOYMENT_KEY_SUFFIXES)
                }

    embedder = doc.get("embedder")
    if isinstance(embedder, dict):
        for name, spec in list(embedder.items()):
            if isinstance(spec, dict) and isinstance(spec.get("params"), dict):
                spec["params"] = {
                    k: v
                    for k, v in spec["params"].items()
                    if not k.endswith(_DEPLOYMENT_KEY_SUFFIXES)
                }

    return doc


def compute_construction_fingerprint(
    *,
    memory_api: Mapping[str, Any],
    sut_commit: str,
    selection_manifest_sha256: str,
    backend_image: str,
    construction_llm: Mapping[str, Any],
    embedding: Mapping[str, Any],
    infer_enabled: bool,
    classifier: str,
    access_mode: str = "sdk",
    sdk_uncapped: bool = False,
    schema_sha256: str = "",
    code_hashes: Mapping[str, str] | None = None,
) -> str:
    """Compute a deterministic fingerprint covering ONLY memory construction semantics."""
    llm_payload = {
        "model": str(construction_llm.get("model") or ""),
        "max_tokens": (
            None
            if sdk_uncapped
            else construction_llm.get("max_tokens")
        ),
        "thinking_enabled": bool(construction_llm.get("thinking_enabled", False)),
        "reasoning_effort": str(construction_llm.get("reasoning_effort") or ""),
        "temperature": construction_llm.get("temperature"),
    }
    embedding_payload = {
        "model": str(embedding.get("model") or ""),
        "dimensions": embedding.get("dimensions"),
    }
    return canonical_sha256(
        {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "sut_commit": str(sut_commit or ""),
            "selection_manifest_sha256": str(selection_manifest_sha256 or ""),
            "backend_image": str(backend_image or ""),
            "construction_memory_api": _strip_construction_memory_api(memory_api),
            "construction_llm": llm_payload,
            "embedding": embedding_payload,
            "construction_flags": {
                "infer_enabled": bool(infer_enabled),
                "classifier": str(classifier or ""),
                "access_mode": str(access_mode or "sdk"),
                "sdk_uncapped": bool(sdk_uncapped),
                "schema_sha256": str(schema_sha256 or ""),
            },
            "code_hashes": dict(sorted((code_hashes or {}).items())),
        }
    )


def history_stores_root(cache_dir: str | Path) -> Path:
    return Path(cache_dir).resolve() / HISTORY_STORES_SUBDIR


def _touch_last_used(snapshot_dir: Path) -> None:
    try:
        (snapshot_dir / LAST_USED_FILENAME).write_text(_utc_now_iso() + "\n", encoding="utf-8")
    except OSError:
        pass


def _snapshot_last_used_epoch(snapshot_dir: Path) -> float:
    for name in (LAST_USED_FILENAME, SNAPSHOT_MANIFEST_FILENAME):
        path = snapshot_dir / name
        try:
            return path.stat().st_mtime
        except OSError:
            continue
    try:
        return snapshot_dir.stat().st_mtime
    except OSError:
        return 0.0


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                continue
    return total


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
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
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
        stored_histories = set(str(h) for h in (manifest.get("history_ids") or ()))
        if not set(expected).issubset(stored_histories):
            raise ValueError("missing expected histories")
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
            if not (snapshot.history_builds_dir / _history_build_filename(hid)).is_file():
                raise ValueError(f"missing history build artifact for {hid}")
        _touch_last_used(snapshot_dir)
        return SnapshotLease(snapshot, lock_handle)
    except (OSError, ValueError, KeyError, TypeError):
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            lock_handle.close()
        except OSError:
            pass
        return None


def copy_snapshot_backend_data(snapshot: HistoryStoreSnapshot, dest_dir: Path) -> Path:
    """Copy sealed backend-data into an isolated per-run directory without mutating the snapshot."""
    src = snapshot.backend_data_dir
    if not src.is_dir():
        raise FileNotFoundError(f"Snapshot backend-data missing: {src}")
    dest = Path(dest_dir).resolve()
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Try copy-on-write clone first (near-instant on XFS/Btrfs/APFS), preserving UID/permissions on Linux.
    if sys.platform == "linux":
        for cp_cmd in (
            ["cp", "-a", "--reflink=auto", str(src), str(dest)],
            ["cp", "-a", str(src), str(dest)],
        ):
            proc = subprocess.run(
                cp_cmd,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                return dest
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
    elif sys.platform == "darwin":
        proc = subprocess.run(
            ["cp", "-cR", str(src), str(dest)],
            capture_output=True,
            text=True,
            check=False,
        )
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
    """Evict oldest unused snapshots beyond `max_snapshots`, respecting active consumer locks."""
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
        candidates.append((_snapshot_last_used_epoch(child), child))
    candidates.sort(key=lambda item: item[0], reverse=True)
    if len(candidates) <= max_snapshots:
        return []
    evicted: list[str] = []
    for _, snap_dir in candidates[max_snapshots:]:
        if snap_dir.name in protected:
            continue
        lock_path = snap_dir / CONSUMER_LOCK_FILENAME
        try:
            handle = lock_path.open("a+")
        except OSError:
            continue
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # Active consumer holds a shared lock; never evict.
            shutil.rmtree(snap_dir, ignore_errors=True)
            evicted.append(snap_dir.name)
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                handle.close()
            except OSError:
                pass
    return evicted


def publish_snapshot(
    cache_dir: str | Path,
    *,
    construction_fingerprint: str,
    sut_commit: str,
    backend_image: str,
    source_run_id: str,
    run_dir: Path,
    backend_data_dir: Path,
    expected_history_ids: Iterable[str],
    policy: HistoryStoreReusePolicy,
    move_backend_data: bool = False,
) -> Path | None:
    """Atomically publish a clean history-store snapshot if all histories succeeded and disk budget permits."""
    if not policy.allow_write or not construction_fingerprint:
        return None
    expected = sorted({str(hid) for hid in expected_history_ids if str(hid)})
    if not expected:
        return None
    if not backend_data_dir.is_dir():
        return None

    artifact_builds_dir = Path(run_dir) / "artifacts" / "canonical" / "history-builds"
    if not artifact_builds_dir.is_dir():
        return None
    for hid in expected:
        if not (artifact_builds_dir / _history_build_filename(hid)).is_file():
            return None

    # Verify RunStore confirms 100% of history_build jobs succeeded with zero failures.
    run_store_path = Path(run_dir) / "runtime" / "run_store.sqlite3"
    job_id_by_history: dict[str, str] = {}
    if run_store_path.is_file():
        from ..storage.evaluation_jobs import EvaluationJobStore
        from ..storage.run_store import RunStore

        store = EvaluationJobStore(RunStore(run_store_path, read_only=True), read_only=True)
        hist_jobs = [j for j in store.list_jobs(source_run_id) if j.kind == "history_build"]
        succeeded_ids = {j.history_id for j in hist_jobs if j.status == "succeeded"}
        if not hist_jobs or any(j.status != "succeeded" for j in hist_jobs):
            return None
        if not set(expected).issubset(succeeded_ids):
            return None
        job_id_by_history = {j.history_id: j.job_id for j in hist_jobs}

    stores_root = history_stores_root(cache_dir)
    stores_root.mkdir(parents=True, exist_ok=True)
    target_dir = stores_root / construction_fingerprint
    if (target_dir / SNAPSHOT_MANIFEST_FILENAME).is_file():
        _touch_last_used(target_dir)
        return target_dir

    # Enforce free-space guard before allocating snapshot disk space.
    usage = shutil.disk_usage(stores_root)
    free_gb = usage.free / (1024.0 ** 3)
    required_extra_bytes = 0 if move_backend_data else _dir_size_bytes(backend_data_dir)
    projected_free_gb = (usage.free - required_extra_bytes) / (1024.0 ** 3)
    if free_gb < policy.min_free_gb or projected_free_gb < policy.min_free_gb:
        return None

    staging_dir = stores_root / f".staging-{construction_fingerprint[:12]}-{uuid.uuid4().hex[:8]}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        dest_backend = staging_dir / "backend-data"
        if move_backend_data:
            try:
                os.replace(backend_data_dir, dest_backend)
            except OSError:
                shutil.copytree(backend_data_dir, dest_backend, symlinks=True)
        else:
            shutil.copytree(backend_data_dir, dest_backend, symlinks=True)

        dest_builds = staging_dir / "history_builds"
        dest_builds.mkdir(parents=True, exist_ok=True)
        for hid in expected:
            fname = _history_build_filename(hid)
            shutil.copy2(artifact_builds_dir / fname, dest_builds / fname)

        src_qindex = Path(run_dir) / "artifacts" / "canonical" / "history-query-indexes"
        if src_qindex.is_dir():
            dest_qindex = staging_dir / "query_index"
            dest_qindex.mkdir(parents=True, exist_ok=True)
            for hid in expected:
                fname = _history_build_filename(hid)
                if (src_qindex / fname).is_file():
                    shutil.copy2(src_qindex / fname, dest_qindex / fname)

        src_worker_builds = Path(run_dir) / "canonical-worker" / "history_build"
        if src_worker_builds.is_dir():
            dest_metrics = staging_dir / "add_metrics"
            dest_metrics.mkdir(parents=True, exist_ok=True)
            for hid in expected:
                jid = job_id_by_history.get(hid)
                if not jid:
                    continue
                src_am = src_worker_builds / jid / "add_metrics.json"
                if src_am.is_file():
                    shutil.copy2(src_am, dest_metrics / _history_build_filename(hid))

        manifest = {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "construction_fingerprint": construction_fingerprint,
            "sut_commit": sut_commit,
            "backend_image": backend_image,
            "source_run_id": source_run_id,
            "history_ids": expected,
            "backend_data_rel": "backend-data",
            "history_builds_rel": "history_builds",
            "query_index_rel": "query_index",
            "created_at": _utc_now_iso(),
            "size_bytes": _dir_size_bytes(staging_dir),
        }
        _atomic_write_json(staging_dir / SNAPSHOT_MANIFEST_FILENAME, manifest)
        try:
            os.replace(staging_dir, target_dir)
        except OSError:
            if (target_dir / SNAPSHOT_MANIFEST_FILENAME).is_file():
                shutil.rmtree(staging_dir, ignore_errors=True)
                _touch_last_used(target_dir)
                return target_dir
            raise
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    _touch_last_used(target_dir)
    evict_lru_snapshots(
        cache_dir,
        max_snapshots=policy.max_snapshots,
        protect_fingerprints=(construction_fingerprint,),
    )
    return target_dir


def load_snapshot_manifest(snapshot_dir: str | Path) -> HistoryStoreSnapshot:
    snap_root = Path(snapshot_dir).resolve()
    manifest_path = snap_root / SNAPSHOT_MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ValueError(f"History store snapshot manifest missing: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(f"Unsupported history store snapshot manifest: {manifest_path}")
    fp = str(manifest.get("construction_fingerprint") or "").strip()
    if not fp or not str(manifest.get("source_run_id") or "").strip():
        raise ValueError(f"Incomplete history store snapshot manifest: {manifest_path}")
    return HistoryStoreSnapshot(fingerprint=fp, snapshot_dir=snap_root, manifest=manifest)


def materialize_reused_history_builds(
    snapshot: HistoryStoreSnapshot,
    *,
    run_id: str,
    experiment_root: Path,
    artifact_root: Path,
    job_store: Any,
    source_by_history: Mapping[str, str],
) -> int:
    """Materialize sealed history-build artifacts and mark history_build jobs succeeded."""
    reused_at = _utc_now_iso()
    jobs = [j for j in job_store.list_jobs(run_id) if j.kind == "history_build"]
    if not jobs:
        return 0
    builds_out = artifact_root / "canonical" / "history-builds"
    builds_out.mkdir(parents=True, exist_ok=True)
    qindex_out = artifact_root / "canonical" / "history-query-indexes"
    reused_count = 0
    for job in jobs:
        hid = job.history_id
        fname = _history_build_filename(hid)
        src_build = snapshot.history_builds_dir / fname
        if not src_build.is_file():
            raise ValueError(
                f"History store snapshot {snapshot.fingerprint[:12]} missing build artifact for {hid}"
            )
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
        _atomic_write_json(builds_out / fname, build_doc)

        src_qindex = snapshot.query_index_dir / fname
        if src_qindex.is_file():
            qindex_out.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_qindex, qindex_out / fname)

        inherited_source: dict[str, Any] = {
            "source_run_id": snapshot.source_run_id,
            "wall_ms": 0.0,
            "turns": [],
        }
        src_am = snapshot.snapshot_dir / "add_metrics" / fname
        if src_am.is_file():
            try:
                src_am_doc = json.loads(src_am.read_text(encoding="utf-8"))
                if isinstance(src_am_doc, dict):
                    raw_wall = src_am_doc.get("wall_ms")
                    inherited_source = {
                        "source_run_id": snapshot.source_run_id,
                        "wall_ms": float(raw_wall) if raw_wall is not None else 0.0,
                        "turns": list(src_am_doc.get("turns") or []),
                    }
            except (OSError, TypeError, ValueError):
                pass

        worker_dir = experiment_root / "canonical-worker" / "history_build" / job.job_id
        worker_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(
            worker_dir / "add_metrics.json",
            {
                "history_id": hid,
                "source_id": str(source_by_history.get(hid) or ""),
                "status": "reused",
                "wall_ms": None,
                "turns": [],
                "usage": {},
                "inherited_source": inherited_source,
                "reuse": reuse_meta,
            },
        )
        _atomic_write_json(
            worker_dir / "reuse.json",
            {
                "run_id": run_id,
                "history_id": hid,
                **reuse_meta,
            },
        )
        if job.status != "succeeded":
            job_store.mark_history_reused_succeeded(run_id, hid)
        reused_count += 1
    return reused_count


def probe_construction_fingerprint(
    cmd: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float = 60.0,
) -> dict[str, Any] | None:
    """Invoke `run.py fingerprint` and parse its JSON descriptor; returns None on any error."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in reversed((proc.stdout or "").splitlines()):
        text = line.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
            except ValueError:
                return None
            if isinstance(parsed, dict) and parsed.get("construction_fingerprint"):
                return parsed
            return None
    return None

