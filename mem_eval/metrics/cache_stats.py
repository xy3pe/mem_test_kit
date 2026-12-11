"""Centralized cache-events.jsonl parsing and hit-rate aggregation."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CACHE_STAGES: tuple[str, ...] = (
    "extract",
    "dedup.single",
    "dedup.batch",
    "merge",
    "query_rewrite",
    "answer",
    "judge",
    "embedding",
)

_STAGE_COUNTER_KEYS: tuple[str, ...] = (
    "requests",
    "upstream",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "unknown_usage",
    "hits",
    "lookups",
    "requests_with_lookup",
    "fully_cached_requests",
    "partially_cached_requests",
    "errors",
    "business_errors",
    "upstream_items",
    "rate_limited",
    "reasoning_violations",
)


def compute_hit_rate_percent(hits: int, lookups: int) -> float | None:
    """Return percentage cache hit rate (0-100), or None when ``lookups`` is zero."""
    if lookups <= 0:
        return None
    return 100.0 * hits / lookups


def parse_cache_events(path: str | Path) -> Iterator[dict[str, Any]]:
    """Yield complete JSON object lines from a ``cache-events.jsonl`` file."""
    target = Path(path)
    if not target.is_file():
        return
    with target.open(encoding="utf-8") as handle:
        for line in handle:
            if line.endswith("\n") and line.strip():
                yield json.loads(line)


@dataclass
class CacheAggregation:
    """Mutable accumulator for stage-level and phase-level cache statistics."""

    stage_counts: dict[str, dict[str, Counter[str]]] = field(default_factory=dict)
    phase_cache: dict[str, dict[str, dict[str, Counter[str]]]] = field(default_factory=dict)
    prompt_lengths_by_source: dict[str, list[int]] = field(default_factory=dict)

    @classmethod
    def for_sources(
        cls,
        sources: Iterable[str],
        *,
        stages: Iterable[str] = DEFAULT_CACHE_STAGES,
    ) -> CacheAggregation:
        stage_list = tuple(stages)
        src_list = list(sources)
        return cls(
            stage_counts={src: {stage: Counter() for stage in stage_list} for src in src_list},
            phase_cache={
                src: {
                    phase: {kind: Counter(hits=0, lookups=0) for kind in ("llm", "vector")}
                    for phase in ("history_build", "query_eval")
                }
                for src in src_list
            },
            prompt_lengths_by_source={src: [] for src in src_list},
        )

    def record_business_error(self, source_id: str, stage: str) -> None:
        """Increment business_errors counter for ``source_id`` and ``stage``."""
        src_map = self.stage_counts.setdefault(source_id, {})
        src_map.setdefault(stage, Counter())["business_errors"] += 1

    def record_event(
        self,
        source_id: str,
        phase: str,
        row: Mapping[str, Any],
    ) -> None:
        """Incorporate one parsed cache-events.jsonl row."""
        stage = str(row["stage"])
        counters = self.stage_counts.setdefault(source_id, {}).setdefault(stage, Counter())
        kind = "vector" if stage == "embedding" else "llm"
        phase_map = self.phase_cache.setdefault(source_id, {}).setdefault(
            phase, {"llm": Counter(hits=0, lookups=0), "vector": Counter(hits=0, lookups=0)}
        )
        bucket = phase_map[kind]
        hits = int(row.get("hits", 0) or 0)
        lookups = int(row.get("lookups", 0) or 0)
        status = int(row.get("status", 0) or 0)
        bucket["hits"] += hits
        bucket["lookups"] += lookups

        counters["requests"] += 1
        if lookups:
            counters["requests_with_lookup"] += 1
            counters["fully_cached_requests"] += int(hits == lookups and status == 200)
            counters["partially_cached_requests"] += int(0 < hits < lookups)
        for key in ("upstream", "hits", "lookups", "upstream_items"):
            counters[key] += int(row.get(key, 0) or 0)
        if row.get("upstream"):
            usage = row.get("usage") or {}
            if stage != "embedding":
                counters["unknown_usage"] += int(
                    "prompt_tokens" not in usage or "completion_tokens" not in usage
                )
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                counters[key] += int(usage.get(key, 0) or 0)
        counters["errors"] += int(status != 200)
        counters["rate_limited"] += int(status == 429)
        counters["reasoning_violations"] += int(bool(row.get("reasoning_violation")))
        if stage != "embedding" and isinstance(row.get("prompt_length"), int):
            self.prompt_lengths_by_source.setdefault(source_id, []).append(row["prompt_length"])

    def finalize(self) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, Any]]:
        """Return normalized (stage_metrics, phase_cache_metrics) with hit-rate percentages."""
        finalized_stages: dict[str, dict[str, dict[str, Any]]] = {}
        for src, stage_map in sorted(self.stage_counts.items()):
            finalized_stages[src] = {}
            for stage, counter in stage_map.items():
                entry: dict[str, Any] = {
                    key: int(counter.get(key, 0)) for key in _STAGE_COUNTER_KEYS
                }
                entry["hit_rate_percent"] = compute_hit_rate_percent(
                    entry["hits"], entry["lookups"]
                )
                entry["fully_cached_request_percent"] = compute_hit_rate_percent(
                    entry["fully_cached_requests"], entry["requests_with_lookup"]
                )
                finalized_stages[src][stage] = entry

        finalized_phases: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
        for src, phases in sorted(self.phase_cache.items()):
            finalized_phases[src] = {}
            for phase, kinds in phases.items():
                finalized_phases[src][phase] = {}
                for kind, counter in kinds.items():
                    hits = int(counter.get("hits", 0))
                    lookups = int(counter.get("lookups", 0))
                    finalized_phases[src][phase][kind] = {
                        "hits": hits,
                        "lookups": lookups,
                        "hit_rate_percent": compute_hit_rate_percent(hits, lookups),
                    }
        return finalized_stages, finalized_phases


def aggregate_cache_events(
    events: Iterable[tuple[str, str, Mapping[str, Any]]],
    *,
    sources: Iterable[str] = (),
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, Any]]:
    """Aggregate an iterable of ``(source_id, phase, event_row)`` tuples."""
    agg = CacheAggregation.for_sources(sources)
    for source_id, phase, row in events:
        agg.record_event(source_id, phase, row)
    return agg.finalize()


__all__ = [
    "DEFAULT_CACHE_STAGES",
    "CacheAggregation",
    "aggregate_cache_events",
    "compute_hit_rate_percent",
    "parse_cache_events",
]
