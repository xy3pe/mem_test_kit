"""Pure latency statistics, sync/async write profiling, and anti-jitter gate helpers."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, TypeGuard

DEFAULT_LATENCY_GATE_MIN_SAMPLES = 20
DEFAULT_LATENCY_GATE_MIN_DELTA_MS = 50.0

HISTORY_LENGTH_BUCKETS: tuple[tuple[str, str, int, int | None], ...] = (
    ("short_lt50", "<50 turns", 0, 49),
    ("medium_50_199", "50-199 turns", 50, 199),
    ("long_ge200", ">=200 turns", 200, None),
)


@dataclass(frozen=True)
class WriteHistoryInput:
    """Inputs describing one history ingestion build for sync/async write classification."""

    history_wall_ms: float | None
    turn_ack_ms: Sequence[float]
    turn_ready_ms: Sequence[float] = ()
    deferred_build_wall_ms: float | None = None
    has_queued_state: bool = False
    event_count: int = 0
    write_granularity: str = "turn"


@dataclass(frozen=True)
class LatencyGateInput:
    """Inputs for evaluating a single anti-jitter latency regression gate."""

    rule_name: str
    label: str
    base_ms: Any
    head_ms: Any
    sample_count: int
    max_increase_pct: float | None
    min_samples: int = DEFAULT_LATENCY_GATE_MIN_SAMPLES
    min_delta_ms: float = DEFAULT_LATENCY_GATE_MIN_DELTA_MS


def is_finite_number(value: Any) -> TypeGuard[int | float]:
    """Return True when ``value`` is a finite int/float (excluding bool)."""
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def round_opt(value: Any, digits: int = 3) -> float | None:
    """Round ``value`` to ``digits`` decimals, or return None if non-finite."""
    if not is_finite_number(value):
        return None
    return round(float(value), digits)


def compute_distribution(
    values: Sequence[Any],
    *,
    digits: int = 4,
) -> dict[str, Any]:
    """Compute canonical latency distribution with p50/p90/p95/p99/max."""
    ordered = sorted(float(v) for v in values if is_finite_number(v))
    if not ordered:
        return {
            "count": 0,
            "total": 0.0,
            "mean": None,
            "p50": None,
            "p90": None,
            "p95": None,
            "p99": None,
            "max": None,
        }

    def _pct(p: float) -> float:
        idx = (len(ordered) - 1) * p / 100.0
        lo = math.floor(idx)
        hi = math.ceil(idx)
        return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)

    total = sum(ordered)
    return {
        "count": len(ordered),
        "total": round(total, digits),
        "mean": round(total / len(ordered), digits),
        "p50": round(_pct(50.0), digits),
        "p90": round(_pct(90.0), digits),
        "p95": round(_pct(95.0), digits),
        "p99": round(_pct(99.0), digits),
        "max": round(ordered[-1], digits),
    }


def history_length_bucket(event_count: int | None) -> tuple[str, str]:
    """Map history event count to a stable scaling bucket (key, label)."""
    n_events = int(event_count or 0)
    for key, label, lo, hi in HISTORY_LENGTH_BUCKETS:
        if n_events >= lo and (hi is None or n_events <= hi):
            return key, label
    return HISTORY_LENGTH_BUCKETS[-1][0], HISTORY_LENGTH_BUCKETS[-1][1]


def classify_write_history(
    spec: WriteHistoryInput | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Classify a history build as sync or async and compute normalized turn costs."""
    inp = spec if spec is not None else WriteHistoryInput(**kwargs)
    ack_vals = [float(v) for v in inp.turn_ack_ms if is_finite_number(v) and float(v) >= 0.0]
    ready_vals = [float(v) for v in inp.turn_ready_ms if is_finite_number(v) and float(v) >= 0.0]
    sum_ack = sum(ack_vals)
    raw_h_wall = inp.history_wall_ms
    h_wall = (
        float(raw_h_wall)
        if raw_h_wall is not None and is_finite_number(raw_h_wall) and float(raw_h_wall) >= 0.0
        else None
    )
    if h_wall is None and sum_ack > 0:
        h_wall = sum_ack
    raw_deferred = inp.deferred_build_wall_ms
    deferred = (
        float(raw_deferred)
        if raw_deferred is not None and is_finite_number(raw_deferred) and float(raw_deferred) > 0.0
        else 0.0
    )
    async_drain_ms = max(0.0, h_wall - sum_ack) if (h_wall is not None and ack_vals) else 0.0
    async_drain_ms = max(async_drain_ms, deferred)

    ready_exceeds_ack = (
        bool(ready_vals)
        and bool(ack_vals)
        and sum(ready_vals) > sum_ack * 1.15
        and (sum(ready_vals) - sum_ack) > 500.0
    )
    drain_significant = (
        h_wall is not None
        and h_wall > 0.0
        and async_drain_ms > 1000.0
        and (async_drain_ms / h_wall) > 0.05
    )
    write_mode = (
        "async"
        if (inp.has_queued_state or deferred > 0.0 or ready_exceeds_ack or drain_significant)
        else "sync"
    )

    turns_n = max(int(inp.event_count or 0), len(ack_vals))
    effective_turn_ms = (h_wall / turns_n) if (h_wall is not None and turns_n > 0) else None
    turns_per_sec = (
        (turns_n / (h_wall / 1000.0))
        if (h_wall is not None and h_wall > 0 and turns_n > 0)
        else None
    )
    return {
        "write_mode": write_mode,
        "write_granularity": inp.write_granularity,
        "turns_count": turns_n,
        "history_wall_ms": round_opt(h_wall, 3),
        "sum_ack_ms": round_opt(sum_ack, 3) if ack_vals else None,
        "async_drain_ms": round_opt(async_drain_ms, 3),
        "deferred_build_wall_ms": round_opt(deferred, 3),
        "effective_turn_ms": round_opt(effective_turn_ms, 3),
        "turns_per_second": round_opt(turns_per_sec, 3),
        "first_turn_ack_ms": round_opt(ack_vals[0], 3) if ack_vals else None,
        "steady_turn_ack_ms": [round(v, 3) for v in ack_vals[1:]] if len(ack_vals) > 1 else [],
        "turn_ready_ms": [round(v, 3) for v in ready_vals],
    }


def compute_relative_increase_pct(base_val: Any, head_val: Any) -> float | None:
    """Return percentage increase ``(head - base) / base * 100``, or None if base <= 0."""
    if not (is_finite_number(base_val) and is_finite_number(head_val)):
        return None
    base = float(base_val)
    head = float(head_val)
    if base <= 1e-9:
        return None
    return round((head - base) * 100.0 / base, 2)


def evaluate_latency_gate(
    spec: LatencyGateInput | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Evaluate a single anti-jitter latency regression gate."""
    inp = spec if spec is not None else LatencyGateInput(**kwargs)
    if inp.max_increase_pct is None:
        return {"enabled": False, "triggered": False, "skipped_reason": "disabled"}
    if not (is_finite_number(inp.base_ms) and is_finite_number(inp.head_ms)):
        return {
            "enabled": True,
            "triggered": False,
            "skipped_reason": "missing_metric",
            "sample_count": int(inp.sample_count),
        }

    base = float(inp.base_ms)
    head = float(inp.head_ms)
    delta_ms = round(head - base, 2)
    pct = compute_relative_increase_pct(base, head)

    if int(inp.sample_count) < int(inp.min_samples):
        return {
            "enabled": True,
            "triggered": False,
            "skipped_reason": (
                f"insufficient_samples ({int(inp.sample_count)} < {int(inp.min_samples)})"
            ),
            "base_ms": round(base, 2),
            "head_ms": round(head, 2),
            "delta_ms": delta_ms,
            "increase_pct": pct,
            "sample_count": int(inp.sample_count),
        }

    triggered = (
        pct is not None
        and pct > float(inp.max_increase_pct)
        and delta_ms >= float(inp.min_delta_ms)
    )
    result: dict[str, Any] = {
        "enabled": True,
        "triggered": triggered,
        "rule": inp.rule_name,
        "label": inp.label,
        "base_ms": round(base, 2),
        "head_ms": round(head, 2),
        "delta_ms": delta_ms,
        "increase_pct": pct,
        "threshold_pct": float(inp.max_increase_pct),
        "min_delta_ms": float(inp.min_delta_ms),
        "sample_count": int(inp.sample_count),
    }
    if triggered:
        result["message"] = (
            f"{inp.label} 恶化 +{pct:.2f}%（{base:.1f}ms -> {head:.1f}ms，+{delta_ms:.1f}ms，"
            f"n={int(inp.sample_count)}），超过门禁阈值 +{float(inp.max_increase_pct):.2f}%"
        )
    return result


__all__ = [
    "DEFAULT_LATENCY_GATE_MIN_DELTA_MS",
    "DEFAULT_LATENCY_GATE_MIN_SAMPLES",
    "HISTORY_LENGTH_BUCKETS",
    "LatencyGateInput",
    "WriteHistoryInput",
    "classify_write_history",
    "compute_distribution",
    "compute_relative_increase_pct",
    "evaluate_latency_gate",
    "history_length_bucket",
    "is_finite_number",
    "round_opt",
]
