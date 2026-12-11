"""Snapshot policy, construction fingerprinting, manifest loading, and lease primitives."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.timefmt import now_iso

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
_STORE_SECTIONS = ("kv_store", "fulltext_store", "entity_store", "vector_store", "graph_store")
_UNSUPPORTED_SNAPSHOT_STORE_TARGETS = frozenset(
    {"postgres", "pgvector", "opengauss", "sqlite", "shard_routed"}
)


@dataclass(frozen=True)
class HistoryStoreReusePolicy:
    """Resolved read/write reuse mode and disk eviction budgets for history snapshots."""

    mode: str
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
    """Validated immutable history-store snapshot directory and manifest."""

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


@dataclass(frozen=True)
class ConstructionFingerprintInput:
    """Construction-only semantics hashed to produce a history-store snapshot key."""

    memory_api: Mapping[str, Any]
    sut_commit: str
    selection_manifest_sha256: str
    backend_image: str
    construction_llm: Mapping[str, Any]
    embedding: Mapping[str, Any]
    infer_enabled: bool
    classifier: str
    access_mode: str = "sdk"
    sdk_uncapped: bool = False
    schema_sha256: str = ""
    code_hashes: Mapping[str, str] | None = None


class SnapshotLease:
    """Shared flock lease preventing LRU eviction while a snapshot is copied or read."""

    def __init__(self, snapshot: HistoryStoreSnapshot, lock_handle: Any) -> None:
        self.snapshot = snapshot
        self._handle = lock_handle
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(OSError):
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        with suppress(OSError):
            self._handle.close()

    def __enter__(self) -> HistoryStoreSnapshot:
        return self.snapshot

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def history_build_filename(history_id: str) -> str:
    """Return canonical JSON filename for one history build artifact."""
    return canonical_sha256({"schema_version": 1, "history_id": history_id}) + ".json"


def _resolve_reuse_mode(
    raw_mode: str | None,
    cache_scope: str | None,
    llm_cache_mode: str | None,
) -> str:
    default_mode = os.getenv("MINI8_HISTORY_STORE_REUSE", "auto")
    mode_text = (raw_mode if raw_mode is not None else default_mode).strip().lower()
    if mode_text in {"", "auto"}:
        scope = (cache_scope or "").strip().lower()
        llm_mode = (llm_cache_mode or "").strip().lower()
        if scope == "isolated":
            return "off"
        if scope == "shared_ro" or llm_mode == "read-only":
            return "read-only"
        if scope == "shared" or llm_mode in {"", "read-write"}:
            return "read-write"
        return "off"
    if mode_text in {"off", "0", "false", "disabled", "none"}:
        return "off"
    if mode_text in {"read-only", "ro", "readonly"}:
        return "read-only"
    if mode_text in {"read-write", "rw", "readwrite", "on", "1", "true"}:
        return "read-write"
    raise ValueError(
        f"Invalid MINI8_HISTORY_STORE_REUSE={mode_text!r}; "
        "expected auto, read-write, read-only, or off"
    )


def resolve_history_store_policy(
    *,
    raw_mode: str | None = None,
    cache_scope: str | None = None,
    llm_cache_mode: str | None = None,
    max_snapshots: int | str | None = None,
    min_free_gb: float | str | None = None,
) -> HistoryStoreReusePolicy:
    """Resolve effective history-store reuse mode and disk limits from args/env."""
    resolved_mode = _resolve_reuse_mode(raw_mode, cache_scope, llm_cache_mode)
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
    for ns in _STORE_SECTIONS:
        section = memory_api.get(ns)
        if not isinstance(section, Mapping):
            continue
        for name, spec in section.items():
            if isinstance(spec, str):
                target = spec
            elif isinstance(spec, Mapping):
                target = spec.get("target", "")
            else:
                target = ""
            if str(target or "").strip().lower() in _UNSUPPORTED_SNAPSHOT_STORE_TARGETS:
                return (
                    False,
                    f"{ns}.{name} target={target!r} is not self-contained in /bench-data",
                )
    return True, ""


def _strip_globals_section(globals_section: Any) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in globals_section.items():
        excluded = (
            key in _READ_PATH_GLOBAL_EXACT
            or key.startswith(_READ_PATH_GLOBAL_PREFIXES)
            or key.endswith(_DEPLOYMENT_KEY_SUFFIXES)
        )
        if not excluded:
            cleaned[key] = value
    return cleaned


def _strip_params_dict(params: Mapping[str, Any], *, drop_store_params: bool) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in params.items():
        if key.endswith(_DEPLOYMENT_KEY_SUFFIXES):
            continue
        if drop_store_params and key in _STORE_DEPLOYMENT_PARAMS:
            continue
        result[key] = value
    return result


def _strip_llm_section(llm_section: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for name, spec in llm_section.items():
        if name == "rewrite":
            continue
        if isinstance(spec, dict):
            spec_copy = deepcopy(spec)
            params = spec_copy.get("params")
            if isinstance(params, dict):
                spec_copy["params"] = _strip_params_dict(params, drop_store_params=False)
            cleaned[name] = spec_copy
        else:
            cleaned[name] = spec
    return cleaned


def _strip_construction_memory_api(memory_api: Mapping[str, Any]) -> dict[str, Any]:
    """Project ``memory_api`` down to construction-only semantics."""
    doc = deepcopy(dict(memory_api))
    for section in _READ_PATH_SECTIONS:
        doc.pop(section, None)
    if isinstance(doc.get("globals"), dict):
        doc["globals"] = _strip_globals_section(doc["globals"])
    if isinstance(doc.get("llm"), dict):
        doc["llm"] = _strip_llm_section(doc["llm"])
    for ns in _STORE_SECTIONS:
        section = doc.get(ns)
        if isinstance(section, dict):
            for spec in section.values():
                if isinstance(spec, dict) and isinstance(spec.get("params"), dict):
                    spec["params"] = _strip_params_dict(spec["params"], drop_store_params=True)
    embedder = doc.get("embedder")
    if isinstance(embedder, dict):
        for spec in embedder.values():
            if isinstance(spec, dict) and isinstance(spec.get("params"), dict):
                spec["params"] = _strip_params_dict(spec["params"], drop_store_params=False)
    return doc


def compute_construction_fingerprint(spec: ConstructionFingerprintInput) -> str:
    """Compute a deterministic fingerprint covering ONLY memory construction semantics."""
    llm_payload = {
        "model": str(spec.construction_llm.get("model") or ""),
        "max_tokens": None if spec.sdk_uncapped else spec.construction_llm.get("max_tokens"),
        "thinking_enabled": bool(spec.construction_llm.get("thinking_enabled", False)),
        "reasoning_effort": str(spec.construction_llm.get("reasoning_effort") or ""),
        "temperature": spec.construction_llm.get("temperature"),
    }
    embedding_payload = {
        "model": str(spec.embedding.get("model") or ""),
        "dimensions": spec.embedding.get("dimensions"),
    }
    return canonical_sha256(
        {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "sut_commit": str(spec.sut_commit or ""),
            "selection_manifest_sha256": str(spec.selection_manifest_sha256 or ""),
            "backend_image": str(spec.backend_image or ""),
            "construction_memory_api": _strip_construction_memory_api(spec.memory_api),
            "construction_llm": llm_payload,
            "embedding": embedding_payload,
            "construction_flags": {
                "infer_enabled": bool(spec.infer_enabled),
                "classifier": str(spec.classifier or ""),
                "access_mode": str(spec.access_mode or "sdk"),
                "sdk_uncapped": bool(spec.sdk_uncapped),
                "schema_sha256": str(spec.schema_sha256 or ""),
            },
            "code_hashes": dict(sorted((spec.code_hashes or {}).items())),
        }
    )


def history_stores_root(cache_dir: str | Path) -> Path:
    """Return the root directory where history-store snapshots are stored."""
    return Path(cache_dir).resolve() / HISTORY_STORES_SUBDIR


def touch_last_used(snapshot_dir: Path) -> None:
    """Update ``.last-used`` timestamp file to guide LRU eviction."""
    with suppress(OSError):
        (snapshot_dir / LAST_USED_FILENAME).write_text(
            now_iso(utc=True) + "\n",
            encoding="utf-8",
        )


def snapshot_last_used_epoch(snapshot_dir: Path) -> float:
    """Return last-used modification epoch for LRU ordering."""
    for name in (LAST_USED_FILENAME, SNAPSHOT_MANIFEST_FILENAME):
        path = snapshot_dir / name
        with suppress(OSError):
            return path.stat().st_mtime
    with suppress(OSError):
        return snapshot_dir.stat().st_mtime
    return 0.0


def dir_size_bytes(path: Path) -> int:
    """Compute total disk bytes beneath ``path``, ignoring vanishing files."""
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            with suppress(OSError):
                total += (Path(root) / fname).stat().st_size
    return total


def load_snapshot_manifest(snapshot_dir: str | Path) -> HistoryStoreSnapshot:
    """Load and validate a snapshot manifest from disk."""
    snap_root = Path(snapshot_dir).resolve()
    manifest_path = snap_root / SNAPSHOT_MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ValueError(f"History store snapshot manifest missing: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    invalid_version = (
        not isinstance(manifest, dict) or manifest.get("schema_version") != SNAPSHOT_SCHEMA_VERSION
    )
    if invalid_version:
        raise ValueError(f"Unsupported history store snapshot manifest: {manifest_path}")
    fingerprint = str(manifest.get("construction_fingerprint") or "").strip()
    if not fingerprint or not str(manifest.get("source_run_id") or "").strip():
        raise ValueError(f"Incomplete history store snapshot manifest: {manifest_path}")
    return HistoryStoreSnapshot(fingerprint=fingerprint, snapshot_dir=snap_root, manifest=manifest)


def probe_construction_fingerprint(
    cmd: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float = 60.0,
) -> dict[str, Any] | None:
    """Invoke a fingerprint probe command and parse its JSON descriptor; None on error."""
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


__all__ = [
    "CONSUMER_LOCK_FILENAME",
    "DEFAULT_MAX_SNAPSHOTS",
    "DEFAULT_MIN_FREE_GB",
    "HISTORY_STORES_SUBDIR",
    "LAST_USED_FILENAME",
    "SNAPSHOT_MANIFEST_FILENAME",
    "SNAPSHOT_SCHEMA_VERSION",
    "ConstructionFingerprintInput",
    "HistoryStoreReusePolicy",
    "HistoryStoreSnapshot",
    "SnapshotLease",
    "compute_construction_fingerprint",
    "dir_size_bytes",
    "history_build_filename",
    "history_stores_root",
    "is_construction_eligible_for_snapshot",
    "load_snapshot_manifest",
    "probe_construction_fingerprint",
    "resolve_history_store_policy",
    "snapshot_last_used_epoch",
    "touch_last_used",
]
