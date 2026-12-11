"""Canonical timezone (Asia/Shanghai), ISO-8601 timestamps, and duration formatting."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def now_shanghai() -> datetime:
    """Return current timezone-aware datetime in Asia/Shanghai."""
    return datetime.now(SHANGHAI_TZ)


def now_iso(*, utc: bool = False) -> str:
    """Return current ISO-8601 timestamp truncated to seconds."""
    tz = UTC if utc else SHANGHAI_TZ
    return datetime.now(tz).isoformat(timespec="seconds")


def format_shanghai(
    timestamp: str | datetime,
    *,
    fmt: str = "%Y-%m-%d %H:%M:%S",
) -> str:
    """Format an ISO-8601 string or datetime into Asia/Shanghai wall-clock text."""
    if isinstance(timestamp, str):
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    else:
        parsed = timestamp
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(SHANGHAI_TZ).strftime(fmt)


def format_duration(seconds: float | None) -> str:
    """Format elapsed seconds into concise human-readable duration (e.g. ``1h 05m 12s``)."""
    if seconds is None:
        return "-"
    total = max(0.0, float(seconds))
    if total < 60.0:
        return f"{total:.1f}s"
    whole = int(round(total))
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"
