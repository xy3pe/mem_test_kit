"""Read-only aggregation of per-attempt business audit and Gateway audit logs."""

from __future__ import annotations

import json
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

_GATEWAY_PROXY_EVENTS = frozenset(
    {"proxy_request", "proxy_cache_hit", "proxy_error"}
)


def parse_audit_timestamp(value: object) -> float | None:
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
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _iter_jsonl(path: Path) -> Iterable[Mapping[str, Any]]:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                yield {}
                continue
            if isinstance(row, dict):
                yield row
            else:
                yield {}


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


def _finalize_summary(
    summary: dict[str, Any],
    *,
    events: Counter[str],
    statuses: Counter[str],
    first: float | None,
    last: float | None,
    now: float,
) -> None:
    summary["events"] = dict(sorted(events.items()))
    summary["statuses"] = dict(sorted(statuses.items()))
    summary["first_timestamp"] = _iso(first)
    summary["last_timestamp"] = _iso(last)
    summary["last_age_seconds"] = (
        None if last is None else max(0, int(now - last))
    )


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
    events: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    cache_status: Counter[str] = Counter()
    logical_ids: set[str] = set()
    first: float | None = None
    last: float | None = None

    for path in paths:
        try:
            rows = _iter_jsonl(path)
            for row in rows:
                if not row:
                    summary["malformed_records"] += 1
                    continue
                timestamp = parse_audit_timestamp(row.get("timestamp"))
                if timestamp is None or timestamp < cutoff:
                    continue
                summary["records"] += 1
                first = timestamp if first is None else min(first, timestamp)
                last = timestamp if last is None else max(last, timestamp)
                event = str(row.get("event", ""))
                if event:
                    events[event] += 1
                status = row.get("status")
                if status is not None:
                    statuses[str(status)] += 1
                category = str(row.get("category") or row.get("stage") or "")
                if category:
                    categories[category] += 1
                if event == "model_call_attempt":
                    summary["business_attempts"] += 1
                    if category != "embedding":
                        logical_id = str(
                            row.get("logical_request_id")
                            or row.get("correlation_id")
                            or ""
                        )
                        if logical_id:
                            logical_ids.add(logical_id)
                        cache_status[str(row.get("cache_status") or "bypass")] += 1
                elif event == "protocol_failure":
                    summary["protocol_failures"] += 1
        except OSError as exc:
            summary.setdefault("errors", []).append(
                f"{path}: {type(exc).__name__}: {exc}"
            )

    summary["logical_llm_requests"] = len(logical_ids)
    summary["cache_status"] = dict(sorted(cache_status.items()))
    summary["categories"] = dict(sorted(categories.items()))
    _finalize_summary(
        summary,
        events=events,
        statuses=statuses,
        first=first,
        last=last,
        now=now,
    )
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
    events: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    first: float | None = None
    last: float | None = None
    try:
        for row in _iter_jsonl(path):
            if not row:
                summary["malformed_records"] += 1
                continue
            timestamp = parse_audit_timestamp(row.get("timestamp"))
            if timestamp is None or timestamp < cutoff:
                continue
            summary["records"] += 1
            first = timestamp if first is None else min(first, timestamp)
            last = timestamp if last is None else max(last, timestamp)
            event = str(row.get("event", ""))
            events[event] += 1
            status = row.get("status")
            if status is not None:
                statuses[str(status)] += 1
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
            if event == "upstream_key_rate_limited":
                summary["rate_limit_429"] += 1
            elif event == "upstream_key_quota_exceeded":
                summary["quota_rotations"] += 1
            elif event == "upstream_key_auth_failure":
                summary["auth_rotations"] += 1
            if (
                event in {"proxy_request", "proxy_error", "proxy_unexpected_error"}
                and isinstance(status, int)
                and status >= 500
            ):
                summary["transient"] += 1
    except OSError as exc:
        summary["error"] = f"{type(exc).__name__}: {exc}"
    _finalize_summary(
        summary,
        events=events,
        statuses=statuses,
        first=first,
        last=last,
        now=now,
    )
    return summary


def aggregate_audit_observability(
    result_dir: str | Path,
    *,
    window_hours: float,
    now: float | None = None,
) -> dict[str, Any]:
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
