"""Aggregate synchronous Add observations and per-attempt model usage."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


def _empty_usage() -> dict[str, int]:
    return dict.fromkeys(
        (
            "attempts",
            "retries",
            "missing_usage",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
        ),
        0,
    )


def collect_add_usage(path: Path, event_ids: set[str]) -> dict[str, Any]:
    """Collect per-event, per-stage model attempt usage from an audit JSONL file."""
    by_event: dict[str, dict[str, dict[str, dict[str, int]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(_empty_usage))
    )
    with path.open(encoding="utf-8") as audit:
        for line in audit:
            row = json.loads(line)
            event_id = row.get("seed_key")
            if row.get("event") != "model_call_attempt" or event_id not in event_ids:
                continue
            stage = row["stage"]
            if stage != "embedding":
                stage = row.get("metadata", {}).get("construction_component") or stage
            origin = "cache" if row.get("cache_status") == "hit" else "upstream"
            counts = by_event[event_id][stage][origin]
            counts["attempts"] += 1
            counts["retries"] += int(row["attempt"] > 1)
            usage = row.get("usage") or {}
            prompt = usage.get("prompt_tokens")
            completion = usage.get("completion_tokens")
            total = usage.get("total_tokens")
            if (
                not isinstance(prompt, int)
                or isinstance(prompt, bool)
                or not isinstance(completion, int)
            ):
                counts["missing_usage"] += 1
                continue
            if isinstance(completion, bool):
                counts["missing_usage"] += 1
                continue
            counts["prompt_tokens"] += prompt
            counts["completion_tokens"] += completion
            total_val = (
                total
                if isinstance(total, int) and not isinstance(total, bool)
                else prompt + completion
            )
            counts["total_tokens"] += total_val
    return dict(by_event)


def sum_add_usage(turns: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Sum per-turn usage dictionaries across all stages and cache/upstream origins."""
    totals: dict[str, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(_empty_usage))
    for turn in turns:
        for stage, origins in turn["usage"].items():
            for origin, counts in origins.items():
                for field_name, value in counts.items():
                    totals[stage][origin][field_name] += value
    return {stage: dict(origins) for stage, origins in totals.items()}


__all__ = ["collect_add_usage", "sum_add_usage"]
