"""Read-only aggregation of per-attempt business audit and Gateway audit logs."""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_GATEWAY_PROXY_EVENTS = frozenset({"proxy_request", "proxy_cache_hit", "proxy_error"})
_TRANSIENT_EVENTS = frozenset({"proxy_request", "proxy_error", "proxy_unexpected_error"})


@dataclass
class _AuditWindowStats:
    events: Counter[str] = field(default_factory=Counter)
    statuses: Counter[str] = field(default_factory=Counter)
    first: float | None = None
    last: float | None = None

    def observe_timestamp(self, timestamp: float) -> None:
        self.first = timestamp if self.first is None else min(self.first, timestamp)
        self.last = timestamp if self.last is None else max(self.last, timestamp)

    def apply_to(self, summary: dict[str, Any], *, now: float) -> None:
        summary["events"] = dict(sorted(self.events.items()))
        summary["statuses"] = dict(sorted(self.statuses.items()))
        summary["first_timestamp"] = _iso(self.first)
        summary["last_timestamp"] = _iso(self.last)
        summary["last_age_seconds"] = None if self.last is None else max(0, int(now - self.last))


def parse_audit_timestamp(value: object) -> float | None:
    """Parse an audit timestamp (epoch s/ms or ISO-8601) into UTC Unix seconds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        if parsed > 100_000_000_000:
            parsed /= 1000.0
        return parsed if parsed >= 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        numeric = float(text)
    except ValueError:
        pass
    else:
        return parse_audit_timestamp(numeric)
    try:
        parsed_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=UTC)
    return parsed_dt.timestamp()


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _iter_jsonl(path: Path) -> Iterator[Mapping[str, Any]]:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                yield {}
                continue
            yield row if isinstance(row, dict) else {}


def _new_audit_summary(path: Path, *, exists: bool) -> dict[str, Any]:
    return {
        "path": str(path),
        "exists": exists,
        "records": 0,
        "malformed_records": 0,
        "events": {},
        "statuses": {},
        "first_timestamp": None,
        "last_timestamp": None,
        "last_age_seconds": None,
    }


def _is_server_error_status(status: object) -> bool:
    return isinstance(status, int) and not isinstance(status, bool) and status >= 500


def _record_business_row(
    row: Mapping[str, Any],
    summary: dict[str, Any],
    stats: _AuditWindowStats,
    trackers: tuple[Counter[str], Counter[str], set[str]],
) -> None:
    categories, cache_status, logical_ids = trackers
    event = str(row.get("event", ""))
    if event:
        stats.events[event] += 1
    status = row.get("status")
    if status is not None:
        stats.statuses[str(status)] += 1
    category = str(row.get("category") or row.get("stage") or "")
    if category:
        categories[category] += 1
    if event == "model_call_attempt":
        summary["business_attempts"] += 1
        if category != "embedding":
            logical_id = str(row.get("logical_request_id") or row.get("correlation_id") or "")
            if logical_id:
                logical_ids.add(logical_id)
            cache_status[str(row.get("cache_status") or "bypass")] += 1
    elif event == "protocol_failure":
        summary["protocol_failures"] += 1


def _aggregate_business(
    result: Path,
    *,
    cutoff: float,
    now: float,
) -> dict[str, Any]:
    paths = sorted(result.glob("samples/s*/attempt*/api_audit.jsonl"))
    paths.extend(sorted(result.glob("canonical-worker/*/*/api_audit.jsonl")))
    summary = _new_audit_summary(
        result / "samples/s*/attempt*/api_audit.jsonl",
        exists=bool(paths),
    )
    summary["files"] = len(paths)
    summary["business_attempts"] = 0
    summary["logical_llm_requests"] = 0
    summary["cache_status"] = {}
    summary["protocol_failures"] = 0

    stats = _AuditWindowStats()
    categories: Counter[str] = Counter()
    cache_status: Counter[str] = Counter()
    logical_ids: set[str] = set()
    trackers = (categories, cache_status, logical_ids)

    for path in paths:
        try:
            for row in _iter_jsonl(path):
                if not row:
                    summary["malformed_records"] += 1
                    continue
                timestamp = parse_audit_timestamp(row.get("timestamp"))
                if timestamp is None or timestamp < cutoff:
                    continue
                summary["records"] += 1
                stats.observe_timestamp(timestamp)
                _record_business_row(row, summary, stats, trackers)
        except OSError as exc:
            summary.setdefault("errors", []).append(f"{path}: {type(exc).__name__}: {exc}")

    summary["logical_llm_requests"] = len(logical_ids)
    summary["cache_status"] = dict(sorted(cache_status.items()))
    summary["categories"] = dict(sorted(categories.items()))
    stats.apply_to(summary, now=now)
    summary["diagnostic_capture"] = _aggregate_diagnostics(paths, cutoff=cutoff)
    return summary


def _aggregate_diagnostics(
    audit_paths: list[Path],
    *,
    cutoff: float,
) -> dict[str, Any]:
    paths = sorted(
        path.parent / "diagnostics" / "model_io_capture.jsonl"
        for path in audit_paths
        if (path.parent / "diagnostics" / "model_io_capture.jsonl").is_file()
    )
    rows = 0
    malformed = 0
    stages: Counter[str] = Counter()
    for path in paths:
        try:
            for row in _iter_jsonl(path):
                if not row:
                    malformed += 1
                    continue
                timestamp = parse_audit_timestamp(row.get("captured_at"))
                if timestamp is None or timestamp < cutoff:
                    continue
                if row.get("event") != "model_io_capture":
                    malformed += 1
                    continue
                rows += 1
                stages[str(row.get("stage") or "unknown")] += 1
        except OSError:
            malformed += 1
    return {
        "exists": bool(paths),
        "files": len(paths),
        "rows": rows,
        "malformed_records": malformed,
        "stages": dict(sorted(stages.items())),
    }


def _record_gateway_row(
    row: Mapping[str, Any],
    summary: dict[str, Any],
    stats: _AuditWindowStats,
    *,
    provider: str,
) -> None:
    event = str(row.get("event", ""))
    stats.events[event] += 1
    status = row.get("status")
    if status is not None:
        stats.statuses[str(status)] += 1
    if provider == "embedding" and event == "proxy_request":
        summary["requests"] += 1
    if event in _GATEWAY_PROXY_EVENTS:
        summary["proxy_requests"] += 1
    if event == "proxy_request":
        summary["upstream_attempts"] += 1
    elif event == "proxy_cache_hit":
        summary["cache_hits"] += 1
    if event == "proxy_request" and status == 429:
        summary["upstream_429"] += 1
    _record_gateway_key_event(event, status, summary)


def _record_gateway_key_event(
    event: str,
    status: object,
    summary: dict[str, Any],
) -> None:
    if event == "upstream_key_rate_limited":
        summary["rate_limit_429"] += 1
    elif event == "upstream_key_quota_exceeded":
        summary["quota_rotations"] += 1
    elif event == "upstream_key_auth_failure":
        summary["auth_rotations"] += 1
    if event in _TRANSIENT_EVENTS and _is_server_error_status(status):
        summary["transient"] += 1


def _aggregate_gateway(
    path: Path,
    *,
    cutoff: float,
    now: float,
    provider: str,
) -> dict[str, Any]:
    summary = _new_audit_summary(path, exists=path.is_file())
    summary.update(
        {
            "provider": provider,
            "requests": 0,
            "proxy_requests": 0,
            "upstream_attempts": 0,
            "cache_hits": 0,
            "upstream_429": 0,
            "rate_limit_429": 0,
            "quota_rotations": 0,
            "auth_rotations": 0,
            "transient": 0,
        }
    )
    if not path.is_file():
        return summary
    stats = _AuditWindowStats()
    try:
        for row in _iter_jsonl(path):
            if not row:
                summary["malformed_records"] += 1
                continue
            timestamp = parse_audit_timestamp(row.get("timestamp"))
            if timestamp is None or timestamp < cutoff:
                continue
            summary["records"] += 1
            stats.observe_timestamp(timestamp)
            _record_gateway_row(row, summary, stats, provider=provider)
    except OSError as exc:
        summary["error"] = f"{type(exc).__name__}: {exc}"
    stats.apply_to(summary, now=now)
    return summary


def aggregate_audit_observability(
    result_dir: str | Path,
    *,
    window_hours: float,
    now: float | None = None,
) -> dict[str, Any]:
    """Aggregate rolling business and Gateway audit metrics within ``window_hours``."""
    if window_hours <= 0:
        raise ValueError("window_hours must be positive")
    collected = time.time() if now is None else float(now)
    cutoff = collected - float(window_hours) * 3600.0
    result = Path(result_dir)
    runtime = result / "runtime"
    business = _aggregate_business(result, cutoff=cutoff, now=collected)
    llm = _aggregate_gateway(
        runtime / "llm_gateway_audit.jsonl",
        cutoff=cutoff,
        now=collected,
        provider="llm",
    )
    embedding = _aggregate_gateway(
        runtime / "embedding_gateway_audit.jsonl",
        cutoff=cutoff,
        now=collected,
        provider="embedding",
    )
    cache_status = business["cache_status"]
    rolling = {
        "business_attempts": business["business_attempts"],
        "logical_llm_requests": business["logical_llm_requests"],
        "proxy_requests": llm["proxy_requests"],
        "upstream_attempts": llm["upstream_attempts"],
        "cache_hit": int(cache_status.get("hit", 0)),
        "cache_miss": int(cache_status.get("miss", 0)),
        "cache_bypass": int(cache_status.get("bypass", 0)),
        "parse_failures": business["protocol_failures"],
        "rate_limit_429": llm["rate_limit_429"],
        "quota": llm["quota_rotations"],
        "auth": llm["auth_rotations"],
        "transient": llm["transient"],
        "bge_requests": embedding["requests"],
        "bge_429": embedding["upstream_429"],
    }
    return {
        "window_hours": float(window_hours),
        "window_start": _iso(cutoff),
        "collected_at": _iso(collected),
        "business": business,
        "gateway": {"llm": llm, "embedding": embedding},
        "rolling": rolling,
    }


__all__ = ["aggregate_audit_observability", "parse_audit_timestamp"]
