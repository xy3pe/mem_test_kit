"""Shared I/O, config, provenance, scope, and usage helpers for canonical worker jobs."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any, TypeGuard

from mem_eval.common.contracts.dataset_types import DatasetScope
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.contracts.sut import SUTScope
from mem_eval.engine.jiuwen_config import load_jiuwen_config
from mem_eval.engine.launcher.manifest import history_build_path, history_query_index_path
from mem_eval.engine.sut_config import (
    EvaluatorComparisonConfig,
    SUTRuntimeConfig,
    load_evaluator_config,
    load_sut_config,
)
from mem_eval.metrics.report_models import CANONICAL_CUTOFFS
from mem_eval.model_access.common_call import append_audit
from mem_eval.model_access.llm_adapter import LLMAdapter
from mem_eval.model_access.qa_adapter_factory import build_qa_adapters
from mem_eval.sut.observer import snapshot_value

RUNNING_METRICS_FLUSH_TURNS = 50
RUNNING_METRICS_FLUSH_SECONDS = 5.0
_COMPACT_CONTENT_LIMIT = 400
_SUT_KEYS = (
    "attempts",
    "retries",
    "missing_usage",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
)
_QUERY_INT_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "upstream_prompt_tokens",
    "upstream_completion_tokens",
    "upstream_total_tokens",
    "upstream_requests",
    "attempts",
    "failures",
    "missing_usage",
    "upstream_latency_count",
)
_QUERY_FLOAT_KEYS = (
    "latency_ms_sum",
    "latency_ms_max",
    "upstream_latency_ms_sum",
    "upstream_latency_ms_max",
)


def is_strict_int(value: Any) -> TypeGuard[int]:
    """Return True iff ``value`` is an ``int`` and not a ``bool``."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_strict_number(value: Any) -> TypeGuard[int | float]:
    """Return True iff ``value`` is an ``int`` or ``float`` and not a ``bool``."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def read_json(path: str | Path) -> Mapping[str, Any]:
    """Read and validate a UTF-8 JSON object file."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"expected JSON object: {path}")
    return payload


def write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    fsync: bool = True,
    indent: int | None = 2,
    already_snapshotted: bool = False,
) -> None:
    """Atomically write JSON with optional fsync and optional pre-snapshotted bypass."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    data = payload if already_snapshotted else snapshot_value(payload)
    with temporary.open("w", encoding="utf-8") as handle:
        if indent is None:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(data, handle, ensure_ascii=False, indent=indent)
        handle.write("\n")
        handle.flush()
        if fsync:
            os.fsync(handle.fileno())
    os.replace(temporary, path)


def should_flush_running_metrics(turn_count: int, last_flush_at: float, now: float) -> bool:
    """Return True when throttled running add_metrics.json should be flushed to disk."""
    periodic = turn_count % RUNNING_METRICS_FLUSH_TURNS == 0
    return turn_count == 1 or periodic or (now - last_flush_at) >= RUNNING_METRICS_FLUSH_SECONDS


def load_comparison_configs(
    args: argparse.Namespace,
) -> tuple[SUTRuntimeConfig | None, EvaluatorComparisonConfig | None]:
    """Load optional paired SUT and comparison evaluator YAML configurations."""
    sut_path, eval_path = getattr(args, "sut_config", None), getattr(args, "evaluator_config", None)
    sut_cfg = load_sut_config(sut_path) if sut_path else None
    eval_cfg = load_evaluator_config(eval_path) if eval_path else None
    if (sut_cfg is None) != (eval_cfg is None):
        raise ValueError("sut-config and evaluator-config must be supplied together")
    return sut_cfg, eval_cfg


def top_ns(config: EvaluatorComparisonConfig | None) -> tuple[int, ...]:
    """Return active retrieval cutoffs for the evaluator configuration."""
    return config.top_ns if config is not None else CANONICAL_CUTOFFS


def _is_es_not_found(exc: Exception) -> bool:
    info = getattr(exc, "info", None)
    return getattr(exc, "status_code", None) == 404 or (
        isinstance(info, Mapping) and info.get("status") == 404
    )


def refresh_elasticsearch_indexes(client: Any, indexes: tuple[str, ...] | list[str]) -> list[str]:
    """Flush pending ES refresh='false' writes once before seal() and query_eval."""
    indices = getattr(client, "indices", None)
    refresh = getattr(indices, "refresh", None)
    if not callable(refresh):
        return []
    exists = getattr(indices, "exists", None)
    refreshed: list[str] = []
    for index_name in indexes:
        if not index_name:
            continue
        try:
            if callable(exists) and not exists(index=index_name):
                continue
            refresh(index=index_name)
        except Exception as exc:
            if _is_es_not_found(exc):
                continue
            raise
        refreshed.append(index_name)
    return refreshed


def _set_milvus_strong_consistency(spec: Any) -> None:
    if not isinstance(spec, dict):
        return
    target, params = spec.get("target"), spec.get("params")
    if target == "milvus":
        if not isinstance(params, dict):
            params = {}
            spec["params"] = params
        params["consistency_level"] = "Strong"
        return
    if target != "shard_routed" or not isinstance(params, dict):
        return
    for nested_key in ("inner", "table_template"):
        _set_milvus_strong_consistency(params.get(nested_key))
    shards = params.get("shards")
    if isinstance(shards, (dict, list)):
        for shard_spec in shards.values() if isinstance(shards, dict) else shards:
            _set_milvus_strong_consistency(shard_spec)


def query_read_config_payload(memory_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Force Strong Milvus reads in fresh query_eval subprocesses (session_ts=0)."""
    payload = deepcopy(dict(memory_payload))
    if isinstance(payload.get("globals"), dict):
        payload["globals"].pop("add_infer", None)
    if isinstance(payload.get("vector_store"), dict):
        for store_spec in payload["vector_store"].values():
            _set_milvus_strong_consistency(store_spec)
    return payload


def with_strong_milvus_config(config: Any, memory_payload: Mapping[str, Any]) -> Any:
    """Return a Jiuwen ``Config`` upgraded to Strong Milvus consistency when applicable."""
    try:
        from jiuwen_memory.config.config import Config
    except ImportError:
        return config
    return (
        Config.from_dict(query_read_config_payload(memory_payload))
        if isinstance(config, Config)
        else config
    )


def load_memory_config(path: str | Path) -> tuple[Any, dict[str, Any]]:
    """Load Jiuwen ``Config`` and normalized memory payload without arm metadata."""
    config, payload, _arm = load_jiuwen_config(path)
    return config, payload


def runtime_scope(payload: Mapping[str, Any]) -> Any:
    """Build a Jiuwen ``Scope`` (or offline ``DatasetScope``) from a history artifact."""
    raw = payload.get("runtime_scope")
    if not isinstance(raw, Mapping):
        raise ValueError("history artifact runtime_scope must be an object")
    kwargs = {
        "org": str(raw["org"]),
        "user": str(raw["user"]),
        "agent": str(raw.get("agent", "")),
        "session": str(raw.get("session", "")),
    }
    try:
        from jiuwen_memory.common.type_def import Scope

        return Scope(**kwargs)
    except ImportError:
        return DatasetScope(**kwargs)


def validate_job(path: str | Path, kind: str) -> Mapping[str, Any]:
    """Read a worker job JSON file and verify its ``kind`` matches."""
    job = read_json(path).get("job")
    if not isinstance(job, Mapping):
        raise ValueError("job file must contain a job object")
    if job.get("kind") != kind:
        raise ValueError(f"job kind differs: expected {kind}, got {job.get('kind')}")
    return job


def http_sut_scope(
    *, run_id: str, history_id: str, method_fingerprint: str, deployment_id: str, attempt: int
) -> SUTScope:
    """Derive the deterministic HTTP native-SUT scope for one history build attempt."""
    store_id = canonical_sha256(
        {"schema_version": 1, "run_id": run_id, "history_id": history_id, "attempt": attempt}
    )
    return SUTScope(
        run_id=run_id,
        history_id=history_id,
        store_id=store_id,
        store_attempt=attempt,
        method_fingerprint=method_fingerprint,
        deployment_id=deployment_id,
    )


def canonical_manifest_sha256(manifest: object) -> str:
    """Return canonical SHA-256 digest of a sealed memory store manifest."""
    return canonical_sha256(manifest)


def build_adapters(
    memory_payload: Mapping[str, Any], *, timeout_seconds: float
) -> tuple[LLMAdapter, LLMAdapter]:
    """Construct Answer and Judge ``LLMAdapter`` instances from frozen memory config."""
    return build_qa_adapters(memory_payload, timeout_seconds=timeout_seconds)


def inverse_units(key2ids: Mapping[str, list[str]]) -> dict[str, list[str]]:
    """Invert ``event_id -> [unit_id]`` mapping into sorted ``unit_id -> [event_id]``."""
    inverse: dict[str, list[str]] = {}
    for event_id, unit_ids in key2ids.items():
        for unit_id in unit_ids:
            inverse.setdefault(unit_id, []).append(event_id)
    for values in inverse.values():
        values.sort()
    return inverse


def provenance_index(build: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """Resolve transitive ``unit_id -> (source_event_ids...)`` provenance index."""
    precomputed = build.get("provenance_index")
    if isinstance(precomputed, Mapping):
        return {
            str(uid): tuple(str(ev) for ev in events)
            for uid, events in precomputed.items()
            if isinstance(events, (list, tuple))
        }
    direct = inverse_units(build["key2ids"])
    units = {unit["id"]: unit for unit in build["persisted_units"]}
    resolved: dict[str, tuple[str, ...]] = {}

    def resolve(uid: str, visited: frozenset[str]) -> tuple[str, ...]:
        if uid in visited:
            return ()
        if uid in resolved:
            return resolved[uid]
        unit = units.get(uid, {})
        sources: set[str] = set()
        next_visited = visited | {uid}
        for parent in [*(unit.get("provenance") or ()), unit.get("source_ref")]:
            if parent:
                sources.update(resolve(parent, next_visited))
        return tuple(sorted(sources or set(direct.get(uid, ()))))

    for uid in units.keys() | direct.keys():
        resolved[uid] = resolve(uid, frozenset())
    return resolved


def compact_unit_metadata(unit: Mapping[str, Any]) -> dict[str, str]:
    """Extract compact display/provenance metadata for one persisted unit."""
    segments = unit.get("segments")
    seg_list = segments if isinstance(segments, (list, tuple)) else ()
    content = " ".join(
        str(seg.get("content") or "").strip()
        for seg in seg_list
        if isinstance(seg, Mapping) and str(seg.get("content") or "").strip()
    ).strip()
    if len(content) > _COMPACT_CONTENT_LIMIT:
        content = content[: _COMPACT_CONTENT_LIMIT - 1].rstrip() + "…"
    temporal = unit["temporal"] if isinstance(unit.get("temporal"), Mapping) else {}
    sys_meta = unit["system_metadata"] if isinstance(unit.get("system_metadata"), Mapping) else {}
    ts = str(
        temporal.get("t_event") or temporal.get("t_message") or sys_meta.get("timestamp") or ""
    )
    return {
        "unit_id": str(unit.get("id") or ""),
        "content": content,
        "timestamp": ts,
        "speaker": str(sys_meta.get("speaker") or ""),
        "session_id": str(sys_meta.get("session_id") or ""),
        "turn_id": str(sys_meta.get("turn_id") or ""),
    }


def build_query_index_payload(
    history_id: str,
    *,
    key_sessions: Mapping[str, list[str]],
    key2ids: Mapping[str, list[str]],
    persisted_payloads: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build lightweight query-lookup index artifact excluding heavy observer traces."""
    provenance = provenance_index({"key2ids": key2ids, "persisted_units": persisted_payloads})
    units_by_id = {
        str(unit["id"]): compact_unit_metadata(unit)
        for unit in persisted_payloads
        if isinstance(unit, Mapping) and str(unit.get("id") or "")
    }
    return {
        "schema_version": 1,
        "history_id": history_id,
        "key_sessions": dict(key_sessions),
        "provenance_index": {uid: list(events) for uid, events in provenance.items()},
        "units_by_id": units_by_id,
    }


def load_query_build_payload(
    artifact_root: Path, history_id: str, *, allow_index: bool = True
) -> Mapping[str, Any]:
    """Load lightweight history query index when available, falling back to full build."""
    if allow_index:
        index_path = artifact_root / history_query_index_path(history_id)
        if index_path.is_file():
            return read_json(index_path)
    return read_json(artifact_root / history_build_path(history_id))


def usage_from_sut_observations(observations: Any) -> dict[str, Any]:
    """Aggregate HTTP SUT observation records by stage and cache/upstream origin."""
    totals: dict[str, dict[str, dict[str, int]]] = {}
    for observation in observations:
        row = snapshot_value(observation)
        if not isinstance(row, Mapping) or row.get("usage_status") == "not_applicable":
            continue
        usage = row.get("usage") or {}
        if not isinstance(usage, Mapping):
            continue
        stage = str(row.get("work_kind", "unknown"))
        origin = "cache" if str(row.get("usage_status", "")).lower() == "cache" else "upstream"
        counts = totals.setdefault(
            stage, {"cache": dict.fromkeys(_SUT_KEYS, 0), "upstream": dict.fromkeys(_SUT_KEYS, 0)}
        )[origin]
        counts["attempts"] += 1
        counts["retries"] += int(row.get("metadata", {}).get("attempt", 1) > 1)
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if not is_strict_int(prompt) or not is_strict_int(completion):
            counts["missing_usage"] += 1
            continue
        total = usage.get("total_tokens")
        counts["prompt_tokens"] += prompt
        counts["completion_tokens"] += completion
        counts["total_tokens"] += total if is_strict_int(total) else prompt + completion
    return totals


def sut_usage_metrics(usage: Mapping[str, Any]) -> dict[str, float]:
    """Flatten nested SUT observation usage into ``sut_*`` float metric fields."""
    totals = dict.fromkeys(
        ("attempts", "prompt_tokens", "completion_tokens", "total_tokens", "missing_usage"), 0
    )
    for stages in usage.values():
        if not isinstance(stages, Mapping):
            continue
        for counts in stages.values():
            if not isinstance(counts, Mapping):
                continue
            for name in totals:
                value = counts.get(name, 0)
                if is_strict_int(value):
                    totals[name] += value
    return {f"sut_{name}": float(value) for name, value in totals.items()}


def _empty_query_usage_bucket() -> dict[str, Any]:
    return {
        "usage_observed": False,
        **dict.fromkeys(_QUERY_INT_KEYS, 0),
        **dict.fromkeys(_QUERY_FLOAT_KEYS, 0.0),
        "cache": {"hit": 0, "miss": 0, "bypass": 0, "unknown": 0},
    }


def _apply_attempt_row(targets: list[dict[str, Any]], row: Mapping[str, Any]) -> str:
    raw_cache = str(row.get("cache_status", "unknown"))
    cache_status = raw_cache if raw_cache in {"hit", "miss", "bypass"} else "unknown"
    latency = row.get("elapsed_ms")
    latency_val = float(latency) if is_strict_number(latency) else None
    failed = row.get("status") not in {None, "success", "succeeded"}
    for target in targets:
        target["usage_observed"] = True
        target["attempts"] += 1
        target["failures"] += int(failed)
        target["cache"][cache_status] += 1
        target["upstream_requests"] += int(cache_status != "hit")
        if latency_val is not None:
            target["latency_ms_sum"] += latency_val
            target["latency_ms_max"] = max(target["latency_ms_max"], latency_val)
            if cache_status != "hit":
                target["upstream_latency_ms_sum"] += latency_val
                target["upstream_latency_ms_max"] = max(
                    target["upstream_latency_ms_max"], latency_val
                )
                target["upstream_latency_count"] += 1
    return cache_status


def _apply_usage_tokens(
    targets: list[dict[str, Any]], usage: Mapping[str, Any], cache_status: str
) -> None:
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not is_strict_int(prompt) or not is_strict_int(completion):
        for target in targets:
            target["missing_usage"] += 1
        return
    raw_total = usage.get("total_tokens")
    total = raw_total if is_strict_int(raw_total) else prompt + completion
    for target in targets:
        target["prompt_tokens"] += prompt
        target["completion_tokens"] += completion
        target["total_tokens"] += total
        if cache_status != "hit":
            target["upstream_prompt_tokens"] += prompt
            target["upstream_completion_tokens"] += completion
            target["upstream_total_tokens"] += total


def collect_query_usage(path: Path, query_id: str, *, start_offset: int = 0) -> dict[str, Any]:
    """Aggregate model call attempts, token usage, and wall/upstream latencies for one query."""
    result: dict[str, Any] = {**_empty_query_usage_bucket(), "by_stage": {}}
    if not path.is_file():
        return result
    with path.open(encoding="utf-8") as handle:
        handle.seek(start_offset)
        lines = handle.readlines()
    for line in lines:
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("event") != "model_call_attempt" or str(row.get("query_id", "")) != query_id:
            continue
        stage = str(row.get("stage", "") or "unknown")
        targets = [result, result["by_stage"].setdefault(stage, _empty_query_usage_bucket())]
        _apply_usage_tokens(targets, row.get("usage") or {}, _apply_attempt_row(targets, row))
    return result


def record_sut_query_audit(
    observations: Any, audit_path: Path, *, query_id: str, run_id: str
) -> None:
    """Append deduplicated HTTP SUT query observations to ``api_audit.jsonl``."""
    recorded: set[Any] = set()
    if audit_path.is_file():
        recorded = {
            json.loads(line).get("observation_id")
            for line in audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    for obs in observations:
        skip = (
            obs.query_id != query_id
            or obs.usage_status == "not_applicable"
            or obs.observation_id in recorded
        )
        if skip:
            continue
        meta = obs.metadata
        append_audit(
            {
                "event": "model_call_attempt",
                "query_id": query_id,
                "run_id": run_id,
                "stage": obs.work_kind,
                "status": obs.state,
                "elapsed_ms": obs.duration_ms,
                "usage": dict(obs.usage),
                "cache_status": meta.get("cache_status", "bypass"),
                "observation_id": obs.observation_id,
                "logical_request_id": meta.get("logical_request_id", obs.observation_id),
                "business_attempt_id": obs.observation_id,
                "attempt": meta.get("attempt", 1),
                "model": meta.get("model"),
            },
            audit_path,
        )
        recorded.add(obs.observation_id)
