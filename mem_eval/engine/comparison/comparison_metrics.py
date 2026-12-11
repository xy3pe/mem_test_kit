"""Metric extraction, audited query costs, cache comparability, and deltas for arm comparison."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CACHE_HIT_RATE_DIFF_WARN_THRESHOLD = 0.05

_USAGE_COUNT_FIELDS = (
    "attempts",
    "retries",
    "missing_usage",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
)

_EXTRA_MEAN_METRICS = (
    "answer_context_tokens",
    "returned_text_tokens",
    "memory_retrieval_e2e_wall_ms",
    "storage_recall_wall_ms",
    "answer_latency_ms",
    "answer_upstream_latency_ms",
    "judge_latency_ms",
    "judge_upstream_latency_ms",
)

_DELTA_METRIC_NAMES = (
    "event_recall",
    "event_precision",
    "event_hit",
    "session_recall",
    "primary_metric_value",
    *_EXTRA_MEAN_METRICS,
    "total_query_latency_ms",
    "wall_latency_ms",
    "upstream_latency_ms",
    "cache_hit_rate",
    "query_prompt_tokens",
    "query_completion_tokens",
    "query_total_tokens",
    "query_upstream_requests",
)


class CanonicalComparisonError(RuntimeError):
    """Canonical reports cannot be compared without changing evaluation semantics."""


@dataclass(frozen=True)
class ArmReport:
    """Loaded canonical report JSON together with optional run root directory."""

    name: str
    path: Path
    run_root: Path | None
    payload: Mapping[str, Any]

    def _require_mapping(self, field: str) -> Mapping[str, Any]:
        value = self.payload.get(field)
        if not isinstance(value, Mapping):
            raise CanonicalComparisonError(f"{self.name}: {field} must be an object")
        return value

    @property
    def campaign(self) -> Mapping[str, Any]:
        return self._require_mapping("campaign")

    @property
    def groups(self) -> tuple[Mapping[str, Any], ...]:
        value = self.payload.get("groups")
        if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
            raise CanonicalComparisonError(f"{self.name}: groups must be an array")
        return tuple(value)

    @property
    def extra(self) -> Mapping[str, Any]:
        return self._require_mapping("extra")


def is_plain_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_real_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def read_json_object(path: Path) -> Mapping[str, Any]:
    """Read and parse a JSON object from ``path``, raising ``CanonicalComparisonError``."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CanonicalComparisonError(f"cannot read report {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CanonicalComparisonError(f"report must be a JSON object: {path}")
    return payload


def _metric_value(group: Mapping[str, Any], path: Sequence[str]) -> float | int | None:
    value: Any = group.get("metrics", {})
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value if is_real_number(value) else None


def _first_metric(group: Mapping[str, Any], *paths: Sequence[str]) -> float | int | None:
    for path in paths:
        value = _metric_value(group, path)
        if value is not None:
            return value
    return None


def group_summary(
    group: Mapping[str, Any],
    audited_cost: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract normalized retrieval, QA, latency, cache, and token metrics for one group."""
    top_k = group["top_k"]
    metrics = group["metrics"]
    result: dict[str, Any] = {
        "status_counts": dict(metrics.get("status_counts", {})),
        "retrieval_query_count": int(metrics.get("retrieval_query_count", 0)),
        "qa_query_count": int(metrics.get("qa_query_count", 0)),
        "graded_retrieval_count": int(metrics.get("graded_retrieval_count", 0)),
        "event_recall": _metric_value(group, ("event_metrics", f"recall@{top_k}")),
        "event_precision": _metric_value(group, ("event_metrics", f"precision@{top_k}")),
        "event_hit": _metric_value(group, ("event_metrics", f"hit@{top_k}")),
        "session_recall": _metric_value(group, ("session_metrics", f"session_recall@{top_k}")),
        "primary_metric_name": str(metrics.get("primary_score", {}).get("name", "")),
        "primary_metric_value": _metric_value(group, ("primary_score", "value")),
        "total_query_latency_ms": _metric_value(group, ("latency_ms", "p50")),
        "wall_latency_ms": _first_metric(group, ("wall_latency_ms", "p50"), ("latency_ms", "p50")),
        "upstream_latency_ms": _metric_value(group, ("upstream_latency_ms", "p50")),
        "upstream_sample_count": _first_metric(
            group, ("upstream_sample_count",), ("upstream_latency_ms", "count")
        ),
        "cache_hit_rate": _first_metric(group, ("cache_hit_rate",), ("cache", "hit_rate")),
        "query_prompt_tokens": _metric_value(group, ("usage", "prompt_tokens")),
        "query_completion_tokens": _metric_value(group, ("usage", "completion_tokens")),
        "query_total_tokens": _metric_value(group, ("usage", "total_tokens")),
        "query_upstream_requests": _metric_value(group, ("cache", "upstream_requests")),
    }
    for metric_name in _EXTRA_MEAN_METRICS:
        result[metric_name] = _metric_value(group, ("extra_metrics", metric_name, "mean"))
    _apply_audited_group_cost(result, audited_cost)
    return result


def _apply_audited_group_cost(
    result: dict[str, Any], audited_cost: Mapping[str, Any] | None
) -> None:
    total = audited_cost.get("total") if isinstance(audited_cost, Mapping) else None
    if not isinstance(total, Mapping):
        return
    for dest, src in (
        ("query_prompt_tokens", "prompt_tokens"),
        ("query_completion_tokens", "completion_tokens"),
        ("query_total_tokens", "total_tokens"),
        ("query_upstream_requests", "upstream_requests"),
    ):
        result[dest] = total.get(src)
    cache_counts = total.get("cache")
    hit_rate = (
        _hit_rate_from_mappings((cache_counts,)) if isinstance(cache_counts, Mapping) else None
    )
    if hit_rate is not None:
        result["cache_hit_rate"] = hit_rate


def _hit_rate_from_mappings(mappings: Sequence[Mapping[str, Any]]) -> float | None:
    hits = 0
    total = 0
    for mapping in mappings:
        for key, value in mapping.items():
            if is_plain_int(value):
                total += int(value)
                if key == "hit":
                    hits += int(value)
    return hits / total if total > 0 else None


def usage_totals(usage: Mapping[str, Any]) -> dict[str, int]:
    """Flatten nested stage/origin usage counters into embedding vs construction LLM totals."""
    result: dict[str, int] = defaultdict(int)
    for stage, origins in usage.items():
        if not isinstance(origins, Mapping):
            continue
        prefix = "embedding" if stage == "embedding" else "construction_llm"
        for counts in origins.values():
            if not isinstance(counts, Mapping):
                continue
            for name in _USAGE_COUNT_FIELDS:
                value = counts.get(name, 0)
                if is_plain_int(value):
                    result[f"{prefix}_{name}"] += int(value)
    return dict(sorted(result.items()))


def _empty_query_cost() -> dict[str, Any]:
    return {
        "attempts": 0,
        "failures": 0,
        "missing_usage": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "upstream_prompt_tokens": 0,
        "upstream_completion_tokens": 0,
        "upstream_total_tokens": 0,
        "upstream_requests": 0,
        "latency_ms_sum": 0.0,
        "upstream_latency_ms_sum": 0.0,
        "upstream_latency_count": 0,
        "cache": {"hit": 0, "miss": 0, "bypass": 0, "unknown": 0},
    }


def _add_query_cost(target: dict[str, Any], row: Mapping[str, Any]) -> None:
    target["attempts"] += 1
    if row.get("status") not in {None, "success", "succeeded"}:
        target["failures"] += 1
    cache_status = str(row.get("cache_status", "unknown"))
    if cache_status not in target["cache"]:
        cache_status = "unknown"
    target["cache"][cache_status] += 1
    is_upstream = cache_status != "hit"
    if is_upstream:
        target["upstream_requests"] += 1
    elapsed = row.get("elapsed_ms")
    if is_real_number(elapsed):
        elapsed_f = float(elapsed)  # type: ignore[arg-type]
        target["latency_ms_sum"] += elapsed_f
        if is_upstream:
            target["upstream_latency_ms_sum"] += elapsed_f
            target["upstream_latency_count"] += 1
    _add_query_usage(target, row.get("usage"), is_upstream=is_upstream)


def _add_query_usage(target: dict[str, Any], usage: object, *, is_upstream: bool) -> None:
    if not isinstance(usage, Mapping):
        target["missing_usage"] += 1
        return
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not is_plain_int(prompt) or not is_plain_int(completion):
        target["missing_usage"] += 1
        return
    total_raw = usage.get("total_tokens")
    total = int(total_raw) if is_plain_int(total_raw) else int(prompt) + int(completion)  # type: ignore[arg-type]
    for prefix in ("", "upstream_") if is_upstream else ("",):
        target[f"{prefix}prompt_tokens"] += int(prompt)  # type: ignore[arg-type]
        target[f"{prefix}completion_tokens"] += int(completion)  # type: ignore[arg-type]
        target[f"{prefix}total_tokens"] += total


def _load_query_groups(query_root: Path) -> dict[str, tuple[str, str, str]]:
    query_groups: dict[str, tuple[str, str, str]] = {}
    for path in query_root.glob("*.json"):
        payload = read_json_object(path)
        query = payload.get("query")
        if not isinstance(query, Mapping):
            continue
        query_id = str(query.get("query_id", "")).strip()
        source_id = str(payload.get("source_id", "")).strip()
        family = str(query.get("canonical_family", "")).strip()
        raw_family = str(query.get("raw_family", ""))
        if query_id and source_id and family:
            query_groups[query_id] = (source_id, family, raw_family)
    return query_groups


def audit_query_costs(arm: ArmReport) -> Mapping[str, Any] | None:
    """Aggregate per-stage and per-group query LLM costs from worker audit logs when present."""
    if arm.run_root is None:
        return None
    audit_root = arm.run_root / "experiment/canonical-worker/query_eval"
    query_root = arm.run_root / "artifacts/canonical/queries"
    if not audit_root.is_dir() or not query_root.is_dir():
        return None
    query_groups = _load_query_groups(query_root)

    by_stage: dict[str, dict[str, Any]] = {}
    by_group: dict[tuple[str, str, str], dict[str, Any]] = {}
    mapped_queries: set[str] = set()
    unmatched_records = 0
    malformed_rows = 0

    for path in audit_root.glob("*/api_audit.jsonl"):
        unmatched, malformed = _accumulate_query_audit_file(
            path, query_groups, by_stage, by_group, mapped_queries
        )
        unmatched_records += unmatched
        malformed_rows += malformed

    return {
        "observed_query_count": len(mapped_queries),
        "unmapped_query_count": len(set(query_groups) - mapped_queries),
        "unmatched_record_count": unmatched_records,
        "malformed_row_count": malformed_rows,
        "by_stage": dict(sorted(by_stage.items())),
        "by_group": by_group,
    }


def _accumulate_query_audit_file(
    path: Path,
    query_groups: Mapping[str, tuple[str, str, str]],
    by_stage: dict[str, dict[str, Any]],
    by_group: dict[tuple[str, str, str], dict[str, Any]],
    mapped_queries: set[str],
) -> tuple[int, int]:
    unmatched = 0
    malformed = 0
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(row, Mapping) or row.get("event") != "model_call_attempt":
                continue
            query_id = str(row.get("query_id", "")).strip()
            group = query_groups.get(query_id)
            if group is None:
                unmatched += 1
                continue
            stage = str(row.get("stage", "") or "unknown")
            _add_query_cost(by_stage.setdefault(stage, _empty_query_cost()), row)
            group_cost = by_group.setdefault(group, {"total": _empty_query_cost(), "by_stage": {}})
            _add_query_cost(group_cost["total"], row)
            _add_query_cost(group_cost["by_stage"].setdefault(stage, _empty_query_cost()), row)
            mapped_queries.add(query_id)
    return unmatched, malformed


def cost_summary(
    arm: ArmReport,
    audited_query_costs: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Summarize construction add cost, inherited reuse, and query stage cost for one arm."""
    add = arm.extra.get("add", {})
    reuse = arm.extra.get("reuse", {})
    query_costs = (
        audited_query_costs if audited_query_costs is not None else arm.extra.get("query_costs", {})
    )
    add_items = sorted(add.items()) if isinstance(add, Mapping) else []
    add_by_source = {
        str(source_id): {
            "history_count": values.get("history_count"),
            "turn_count": values.get("turn_count"),
            "history_wall_ms": values.get("history_wall_ms"),
            "turn_wall_ms": values.get("turn_wall_ms"),
            "usage": usage_totals(values["usage"])
            if isinstance(values.get("usage"), Mapping)
            else {},
        }
        for source_id, values in add_items
        if isinstance(values, Mapping)
    }
    inherited = (
        dict(reuse["by_source"])
        if isinstance(reuse, Mapping) and isinstance(reuse.get("by_source"), Mapping)
        else {}
    )
    filtered = (
        {key: value for key, value in query_costs.items() if key != "by_group"}
        if isinstance(query_costs, Mapping)
        else {}
    )
    return {"add_by_source": add_by_source, "inherited_reuse": inherited, "query_costs": filtered}


def latency_comparability(
    before_hit_rate: float | None, after_hit_rate: float | None
) -> dict[str, Any]:
    """Evaluate whether wall-clock latencies across two arms are cache-comparable."""
    warnings: list[str] = []
    before = float(before_hit_rate) if is_real_number(before_hit_rate) else None
    after = float(after_hit_rate) if is_real_number(after_hit_rate) else None
    if any(rate is not None and rate > 0.0 for rate in (before, after)):
        warnings.append("cache_hit_rate_nonzero")
    delta = after - before if before is not None and after is not None else None
    if delta is not None and abs(delta) > CACHE_HIT_RATE_DIFF_WARN_THRESHOLD:
        warnings.append("cache_hit_rate_diff_exceeds_5pct")
    comparable = len(warnings) == 0
    return {
        "comparable": comparable,
        "status": "comparable" if comparable else "not_comparable_due_to_cache",
        "warnings": warnings,
        "hit_rate_before": before,
        "hit_rate_after": after,
        "hit_rate_delta": delta,
    }


def _hit_rate_from_audited(audited_query_costs: Mapping[str, Any] | None) -> float | None:
    if not isinstance(audited_query_costs, Mapping):
        return None
    by_stage = audited_query_costs.get("by_stage")
    if not isinstance(by_stage, Mapping):
        return None
    caches = [
        values["cache"]
        for values in by_stage.values()
        if isinstance(values, Mapping) and isinstance(values.get("cache"), Mapping)
    ]
    return _hit_rate_from_mappings(caches)


def _hit_rate_from_query_costs(arm: ArmReport) -> float | None:
    query_costs = arm.extra.get("query_costs")
    by_stage = query_costs.get("by_stage") if isinstance(query_costs, Mapping) else None
    if not isinstance(by_stage, Mapping):
        return None
    stage_hits = 0
    stage_attempts = 0
    has_upstream_field = False
    for values in by_stage.values():
        if not isinstance(values, Mapping):
            continue
        attempts = values.get("attempts")
        upstream = values.get("upstream_requests")
        if is_plain_int(attempts) and is_plain_int(upstream) and attempts >= upstream >= 0:
            has_upstream_field = True
            stage_attempts += int(attempts)
            stage_hits += int(attempts) - int(upstream)
    return stage_hits / stage_attempts if has_upstream_field and stage_attempts > 0 else None


def _hit_rate_from_groups(arm: ArmReport) -> float | None:
    count_maps: list[Mapping[str, Any]] = []
    for group in arm.groups:
        metrics = group.get("metrics")
        cache = metrics.get("cache") if isinstance(metrics, Mapping) else None
        counts = cache.get("counts") if isinstance(cache, Mapping) else None
        if isinstance(counts, Mapping):
            count_maps.append(counts)
    return _hit_rate_from_mappings(count_maps)


def arm_cache_hit_rate(
    arm: ArmReport,
    audited_query_costs: Mapping[str, Any] | None = None,
) -> float | None:
    """Resolve overall arm cache hit rate from audited logs, extra query costs, or group counts."""
    for candidate in (
        _hit_rate_from_audited(audited_query_costs),
        _hit_rate_from_query_costs(arm),
        _hit_rate_from_groups(arm),
    ):
        if candidate is not None:
            return candidate
    return None


def compute_delta(current: Mapping[str, Any], previous: Mapping[str, Any]) -> dict[str, Any]:
    """Compute numeric metric deltas and latency comparability from ``previous`` to ``current``."""
    values: dict[str, Any] = {}
    for name in _DELTA_METRIC_NAMES:
        before = previous.get(name)
        after = current.get(name)
        if is_real_number(before) and is_real_number(after):
            values[name] = float(after) - float(before)  # type: ignore[arg-type]
    values["latency_comparability"] = latency_comparability(
        previous.get("cache_hit_rate"),
        current.get("cache_hit_rate"),
    )
    return values


__all__ = [
    "CACHE_HIT_RATE_DIFF_WARN_THRESHOLD",
    "ArmReport",
    "CanonicalComparisonError",
    "arm_cache_hit_rate",
    "audit_query_costs",
    "compute_delta",
    "cost_summary",
    "group_summary",
    "is_plain_int",
    "is_real_number",
    "latency_comparability",
    "read_json_object",
    "usage_totals",
]
