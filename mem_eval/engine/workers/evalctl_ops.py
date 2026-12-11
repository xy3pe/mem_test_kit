"""Engine, storage, scheduler, and HTTP gateway operations for evalctl."""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from mem_eval.benchmark.adapters.longmemeval import LongMemEvalDataset, LongMemEvalOptions
from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.errors import ConfigError
from mem_eval.engine.lifecycle import MemoryStoreLifecycle, MemoryStoreRecord, StoreBackendClients
from mem_eval.engine.sample_pipeline import sample_task_payload_sha256
from mem_eval.engine.scheduler import Scheduler
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.backend_clients import open_memory_store_backends


def _names(spec: str) -> frozenset[str]:
    return frozenset(spec.split())


_CACHE_MODES = _names("bypass read-only read-write read-write-required")
_MANIFEST_FIELDS = _names("config_file url pid_file log_file local_tokens")
_LLM_ALLOWED = _names(
    "schema_version revision model_routes upstreams credentials max_upstream_concurrency "
    "rpm_limit rate_limit_cooldown_seconds request_timeout_seconds quota_reset_time "
    "quota_reset_timezone quota_fallback_probe_interval_seconds cache_mode cache_path "
    "cache_reader_connections cache_writer_queue_size cache_zlib_level cache_busy_timeout_ms "
    "cache_write_wait_seconds equivalent_provider_models"
)
_LLM_REQUIRED = _LLM_ALLOWED - {"equivalent_provider_models"}
_EMB_REQUIRED = _names(
    "schema_version revision api_keys max_upstream_concurrency max_inflight_per_key "
    "rpm_limit tpm_limit rate_limit_scope rate_limit_cooldown_seconds"
)


@dataclass(frozen=True)
class GatewayManifestProvider:
    """Validated provider entry parsed from a local gateway manifest JSON file."""

    name: str
    config_file: Path
    url: str
    pid_file: Path
    log_file: Path
    local_tokens: tuple[str, ...]


def _read_json_object(path: str | Path, label: str) -> dict[str, Any]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read {label}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{label} must be a JSON object")
    return raw


def _check_fields(
    raw: Any, required: frozenset[str], name: str, allowed: frozenset[str] | None = None
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} config must be a JSON object")
    unknown = set(raw) - (allowed or required)
    if unknown:
        raise ConfigError(f"unknown {name} config field: {sorted(unknown)[0]}")
    missing = required - set(raw)
    if missing:
        raise ConfigError(f"missing {name} config field: {sorted(missing)[0]}")
    return raw


def _require_pos_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return value


def _validate_llm_config(raw: Any) -> int:
    val = _check_fields(raw, _LLM_REQUIRED, "llm", _LLM_ALLOWED)
    if val["schema_version"] != 3:
        raise ConfigError("llm.schema_version must be 3")
    for key in _names(
        "revision max_upstream_concurrency rpm_limit cache_writer_queue_size cache_busy_timeout_ms"
    ):
        _require_pos_int(val[key], f"llm.{key}")
    if val["cache_mode"] not in _CACHE_MODES:
        raise ConfigError("llm.cache_mode is invalid")
    tz = val["quota_reset_timezone"]
    if not isinstance(tz, str) or not tz.strip():
        raise ConfigError("quota_reset_timezone must be non-empty")
    try:
        ZoneInfo(tz.strip())
    except Exception as exc:
        raise ConfigError(f"invalid quota_reset_timezone: {tz}") from exc
    for key in ("upstreams", "credentials"):
        if not isinstance(val[key], list) or not val[key]:
            raise ConfigError(f"llm.{key} must be a non-empty array")
    if not isinstance(val["model_routes"], dict) or not val["model_routes"]:
        raise ConfigError("llm.model_routes must be a non-empty object")
    return int(val["revision"])


def _validate_embedding_config(raw: Any) -> int:
    val = _check_fields(raw, _EMB_REQUIRED, "embedding")
    if val["schema_version"] != 1:
        raise ConfigError("embedding.schema_version must be 1")
    for key in _names("revision max_upstream_concurrency max_inflight_per_key rpm_limit tpm_limit"):
        _require_pos_int(val[key], f"embedding.{key}")
    if val["rate_limit_scope"] not in {"shared", "per_token"}:
        raise ConfigError("embedding.rate_limit_scope must be shared or per_token")
    keys = val["api_keys"]
    bad = not isinstance(keys, list) or not keys
    if bad or any(not isinstance(item, str) or not item.strip() for item in keys):
        raise ConfigError("api_keys must be a non-empty string array")
    if len(keys) != len({item.strip() for item in keys}):
        raise ConfigError("api_keys contains duplicates")
    return int(val["revision"])


def validate_provider_config(provider_name: str, raw: Any) -> int:
    """Validate a gateway provider JSON object and return its positive revision."""
    if provider_name == "llm":
        return _validate_llm_config(raw)
    if provider_name == "embedding":
        return _validate_embedding_config(raw)
    raise ConfigError(f"unsupported gateway provider: {provider_name}")


def _parse_manifest_provider(name: str, raw_item: Any) -> GatewayManifestProvider:
    item = _check_fields(raw_item, _MANIFEST_FIELDS, f"gateway manifest {name}")
    paths: dict[str, Path] = {}
    for key in ("config_file", "pid_file", "log_file"):
        if not isinstance(item[key], str) or not item[key]:
            raise ConfigError(f"gateway manifest {name}.{key} must be a path")
        paths[key] = Path(item[key])
    url, tokens = item["url"], item["local_tokens"]
    if not isinstance(url, str) or not url.startswith("http://127.0.0.1:"):
        raise ConfigError(f"gateway manifest {name}.url must be a loopback URL")
    bad = not isinstance(tokens, list) or not tokens
    has_bad = bad or any(not isinstance(tok, str) or not tok for tok in tokens)
    if has_bad or len(tokens) != len(set(tokens)):
        raise ConfigError(f"gateway manifest {name}.local_tokens must be unique non-empty strings")
    return GatewayManifestProvider(
        name=name,
        config_file=paths["config_file"],
        url=url.rstrip("/"),
        pid_file=paths["pid_file"],
        log_file=paths["log_file"],
        local_tokens=tuple(tokens),
    )


def load_gateway_manifest(path: str | Path) -> dict[str, GatewayManifestProvider]:
    """Load and strictly validate a local gateway manifest without importing gateway code."""
    value = _check_fields(
        _read_json_object(path, "gateway manifest"),
        _names("schema_version providers"),
        "gateway manifest",
    )
    if value["schema_version"] != 1:
        raise ConfigError("gateway manifest schema_version must be 1")
    providers = value["providers"]
    if not isinstance(providers, dict):
        raise ConfigError("gateway manifest providers must be an object")
    if not {"llm", "embedding"}.issubset(providers):
        raise ConfigError("gateway manifest must contain llm and embedding providers")
    if set(providers) - {"llm", "embedding", "rerank"}:
        raise ConfigError("gateway manifest contains an unknown provider")
    return {name: _parse_manifest_provider(name, providers[name]) for name in providers}


def provider_names(target: str) -> tuple[str, ...]:
    """Expand a gateway provider selector into concrete provider names."""
    if target == "all":
        return ("llm", "embedding")
    if target not in {"llm", "embedding"}:
        raise ValueError("provider must be llm, embedding, or all")
    return (target,)


def request_gateway_json(
    method: str, url: str, *, token: str = "", timeout: float = 5.0
) -> tuple[int, dict[str, Any]]:
    """Send one HTTP request to a local gateway endpoint and decode a JSON object."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(timeout=timeout) as client:
        response = client.request(method, url, headers=headers)
    try:
        payload = response.json()
    except ValueError:
        payload = {"error": {"message": response.text[:500]}}
    if not isinstance(payload, dict):
        payload = {"error": {"message": "Gateway returned non-object JSON"}}
    return response.status_code, payload


def _http_err(exc: Exception, **extra: Any) -> dict[str, Any]:
    return {**extra, "error_type": exc.__class__.__name__, "error": str(exc)}


def gateway_status(
    providers: Mapping[str, GatewayManifestProvider], targets: tuple[str, ...]
) -> dict[str, Any]:
    """Query `/health` and `/metrics` for each selected gateway provider."""
    result: dict[str, Any] = {}
    for name in targets:
        p = providers[name]
        try:
            h_code, health = request_gateway_json("GET", f"{p.url}/health")
            m_code, metrics = request_gateway_json(
                "GET", f"{p.url}/metrics", token=p.local_tokens[0]
            )
            result[name] = {
                "url": p.url,
                "health_http_status": h_code,
                "metrics_http_status": m_code,
                "health": health,
                "metrics": metrics,
            }
        except httpx.HTTPError as exc:
            result[name] = _http_err(exc, url=p.url)
    return result


def wait_for_revision(
    provider: GatewayManifestProvider, revision: int, timeout_seconds: float
) -> dict[str, Any]:
    """Poll `/health` until the gateway reports ``revision`` or fail closed on timeout."""
    deadline = time.monotonic() + timeout_seconds
    last: dict[str, Any] = {}
    while True:
        try:
            status, last = request_gateway_json("GET", f"{provider.url}/health")
            if status == 200 and last.get("revision") == revision:
                return last
        except httpx.HTTPError as exc:
            last = _http_err(exc)
        if time.monotonic() >= deadline:
            raise ConfigError(
                f"revision {revision} was not applied within {timeout_seconds}s: {last}"
            )
        time.sleep(0.25)


@contextmanager
def _locked_config_path(destination: Path) -> Iterator[None]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_suffix(destination.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def publish_provider_config(
    provider: GatewayManifestProvider, candidate_file: str | Path
) -> tuple[int, dict[str, Any]]:
    """Validate and atomically publish a candidate gateway config with increasing revision."""
    raw = _read_json_object(candidate_file, "candidate config")
    cand_rev = validate_provider_config(provider.name, raw)
    dest = provider.config_file
    with _locked_config_path(dest):
        if dest.exists():
            curr_rev = validate_provider_config(
                provider.name, _read_json_object(dest, f"{provider.name} gateway config")
            )
            if cand_rev <= curr_rev:
                raise ConfigError(
                    f"config revision must increase: current={curr_rev} candidate={cand_rev}"
                )
        atomic_write_json(dest, raw)
    return cand_rev, raw


def scale_provider_concurrency(
    provider: GatewayManifestProvider, max_upstream_concurrency: int
) -> tuple[int, dict[str, Any]]:
    """Bump config revision and update ``max_upstream_concurrency`` atomically."""
    if max_upstream_concurrency <= 0:
        raise ConfigError("max_upstream_concurrency must be positive")
    dest = provider.config_file
    with _locked_config_path(dest):
        raw = _read_json_object(dest, f"{provider.name} gateway config")
        raw["revision"] = validate_provider_config(provider.name, raw) + 1
        raw["max_upstream_concurrency"] = max_upstream_concurrency
        next_rev = validate_provider_config(provider.name, raw)
        atomic_write_json(dest, raw)
    return next_rev, raw


def drain_gateways(
    providers: Mapping[str, GatewayManifestProvider],
    targets: tuple[str, ...],
    timeout_seconds: float,
) -> dict[str, Any]:
    """Request graceful drain on each selected gateway provider via `/admin/drain`."""
    results: dict[str, Any] = {}
    for name in targets:
        p = providers[name]
        try:
            status, payload = request_gateway_json(
                "POST",
                f"{p.url}/admin/drain?timeout_seconds={timeout_seconds:g}",
                token=p.local_tokens[0],
                timeout=timeout_seconds + 5.0,
            )
            results[name] = {"http_status": status, **payload}
        except httpx.HTTPError as exc:
            results[name] = _http_err(exc, ok=False)
    return results


def memory_store_roots(values: Sequence[str] | None) -> tuple[Path, ...]:
    """Resolve memory-store scan roots from CLI arguments or ``MEMORY_STORE_ROOTS``."""
    raw = (
        list(values)
        if values
        else [item for item in os.getenv("MEMORY_STORE_ROOTS", "").split(",") if item]
    )
    if not raw:
        raise ValueError("memory-store roots are required via --root or MEMORY_STORE_ROOTS")
    return tuple(Path(item).expanduser().resolve() for item in raw)


def run_store_roots(roots: tuple[Path, ...]) -> tuple[tuple[Path, RunStore, ArtifactStore], ...]:
    """Discover all ``runtime/run_store.sqlite3`` databases under ``roots``."""
    discovered: dict[Path, tuple[Path, RunStore, ArtifactStore]] = {}
    for root in roots:
        direct = root / "runtime/run_store.sqlite3"
        candidates = [direct] if direct.is_file() else root.rglob("run_store.sqlite3")
        for db in candidates:
            if not db.is_file() or db.parent.name != "runtime":
                continue
            res_root = db.parent.parent.resolve()
            discovered[res_root] = (res_root, RunStore(db), ArtifactStore(res_root / "artifacts"))
    return tuple(discovered[key] for key in sorted(discovered))


def _iter_store_records(
    discovered: tuple[tuple[Path, RunStore, ArtifactStore], ...],
) -> Iterator[tuple[Path, RunStore, MemoryStoreLifecycle, MemoryStoreRecord]]:
    for result_root, store, artifacts in discovered:
        lifecycle = MemoryStoreLifecycle(store, artifacts)
        for run in store.list_runs():
            for record in lifecycle.list_records(run.run_id):
                yield result_root, store, lifecycle, record


def redis_aof_storage() -> dict[str, Any]:
    """Measure total bytes under ``REDIS_DATA_DIR`` when configured."""
    raw = os.getenv("REDIS_DATA_DIR", "").strip()
    if not raw:
        return {"path": "", "status": "unconfigured", "storage_bytes": None}
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        return {"path": str(root), "status": "missing", "storage_bytes": None}
    size = sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
    return {"path": str(root), "status": "measured", "storage_bytes": size}


def memory_store_inventory(roots: tuple[Path, ...]) -> dict[str, Any]:
    """Summarize all retained, active, incomplete, and deleted memory stores under ``roots``."""
    discovered = run_store_roots(roots)
    active_ids = {
        store_id
        for _root, store, _artifacts in discovered
        for store_id, _run_id, _purpose in store.list_active_memory_store_references()
    }
    items: list[dict[str, Any]] = []
    totals: dict[str, int] = {}
    for result_root, _store, _lifecycle, rec in _iter_store_records(discovered):
        alloc = rec.allocation
        is_active = alloc.memory_store_id in active_ids
        if rec.deletion_state in {"deleted", "delete_failed"}:
            status = rec.deletion_state
        elif rec.manifest is None:
            status = "incomplete"
        else:
            status = "active" if is_active else rec.manifest.status().value
        totals[status] = totals.get(status, 0) + 1
        meas = rec.manifest.measurements if rec.manifest else None
        stats = {
            name: {
                "object_count": getattr(meas, name).object_count if meas else None,
                "storage_bytes": getattr(meas, name).storage_bytes if meas else None,
            }
            for name in ("redis", "elasticsearch", "milvus")
        }
        stats["redis"] = {
            "database": alloc.redis.database,
            "scope_prefix": alloc.redis.scope_prefix,
            **stats["redis"],
        }
        items.append(
            {
                "memory_store_id": alloc.memory_store_id,
                "run_id": alloc.run_id,
                "sample_id": alloc.sample_id,
                "sample_attempt": alloc.sample_attempt,
                "purpose": alloc.purpose,
                "status": status,
                "active": is_active,
                "result_root": str(result_root),
                "manifest_path": rec.manifest_artifact_path,
                **stats,
            }
        )
    return {
        "total": len(items),
        "statuses": totals,
        "redis_aof": redis_aof_storage(),
        "stores": items,
    }


def find_memory_store(
    roots: tuple[Path, ...], memory_store_id: str
) -> tuple[RunStore, MemoryStoreLifecycle, MemoryStoreRecord]:
    """Locate one memory store record and its owning RunStore across ``roots``."""
    for _root, store, lifecycle, record in _iter_store_records(run_store_roots(roots)):
        if record.allocation.memory_store_id == memory_store_id:
            return store, lifecycle, record
    raise ValueError(f"unknown memory store: {memory_store_id}")


def delete_memory_store_by_id(roots: tuple[Path, ...], memory_store_id: str) -> Mapping[str, Any]:
    """Safely delete one memory store by ID after cross-root active consumer checks."""
    _store, lifecycle, record = find_memory_store(roots, memory_store_id)
    consumer_stores = tuple(item[1] for item in run_store_roots(roots))
    with open_memory_store_backends(record.allocation) as backends:
        clients = StoreBackendClients(
            backends.redis_client, backends.elasticsearch_client, backends.milvus_client
        )
        return lifecycle.delete(record.allocation, clients, consumer_stores=consumer_stores)


def read_expected_samples(path: str | Path) -> tuple[int, ...]:
    """Read deduplicated integer sample IDs from a newline-delimited file."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        values = tuple(int(line.strip()) for line in lines if line.strip())
    except ValueError as exc:
        raise ValueError("expected samples file must contain integers") from exc
    if not values:
        raise ValueError("expected samples file must not be empty")
    return tuple(dict.fromkeys(values))


def parse_sample_list(raw: str) -> tuple[int, ...]:
    """Parse a comma-separated list of integer sample IDs."""
    try:
        return tuple(int(item.strip()) for item in raw.split(",") if item.strip())
    except ValueError as exc:
        raise ValueError("sample list must contain comma-separated integers") from exc


def sample_payload_hashes(data: str, sample_ids: tuple[int, ...], scope_org: str) -> dict[int, str]:
    """Compute canonical task payload SHA-256 hashes for LongMemEval scheduler enqueue."""
    options = LongMemEvalOptions(
        samples=sample_ids,
        scope_org=scope_org,
        granularity="dialogue_turn",
        top_k=200,
        answer_cutoff=50,
        answer_cutoffs=(50, 10, 20),
        infer=True,
        dialogue_turn_max_chars=4096,
    )
    dataset = LongMemEvalDataset(data, options=options)
    queries = dataset.queries()
    if len(queries) != len(sample_ids):
        raise ValueError("sample query count does not match scheduler sample count")
    seeds_by_scope: dict[tuple[str, str], list[Any]] = {}
    for seed in dataset.seeds():
        seeds_by_scope.setdefault((seed.scope.org, seed.scope.user), []).append(seed)
    hashes: dict[int, str] = {}
    for sample_id, query in zip(sample_ids, queries, strict=True):
        seeds = seeds_by_scope.get((query.scope.org, query.scope.user), [])
        if not seeds:
            raise ValueError(f"sample payload hash found no seeds for sample {sample_id}")
        hashes[sample_id] = sample_task_payload_sha256(sample_id, query, seeds)
    return hashes


def scheduler_payload(scheduler: Scheduler) -> dict[str, Any]:
    """Render a scheduler status snapshot into its CLI JSON dictionary."""
    snap = scheduler.status()
    counters = ("queued", "running", "succeeded", "failed", "blocked", "cancelled")
    return {
        "run_id": scheduler.run_id,
        "state": snap.state,
        "terminal": snap.terminal,
        "max_workers": snap.max_workers,
        "queue_limit": snap.schedule.queue_limit,
        "priority": snap.schedule.priority,
        "max_attempts": snap.schedule.max_attempts,
        **{name: getattr(snap, name) for name in counters},
    }
