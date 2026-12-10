"""Translate the benchmark question clock into a public MemoryAPI search predicate."""

from __future__ import annotations

from datetime import UTC, datetime

# Sources whose question_time is only a prompt reference date rather than a shared-timeline
# visibility cutoff:
# - locomo_refined: uses the first session's date as a prompt anchor for the whole dialogue.
# - longmemeval: every question already has an isolated per-question haystack history whose
#   sessions precede the question by construction, and its synthetic question_date HH:MM can
#   fall earlier on the same day than ground-truth haystack answer sessions.
_PROMPT_ONLY_TIME_SOURCES = frozenset({"locomo_refined", "longmemeval"})


def _epoch_ms(dt: datetime) -> int:
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return int(aware.timestamp() * 1000)


def question_message_filter(source_id: str, question_time: str | None) -> dict[str, object] | None:
    """Return a public ``t_message <= cutoff`` filter for shared-timeline benchmarks."""
    if source_id in _PROMPT_ONLY_TIME_SOURCES or not question_time:
        return None
    try:
        cutoff = datetime.fromisoformat(question_time.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid {source_id} question_time: {question_time!r}") from exc
    return {"t_message": {"lte": _epoch_ms(cutoff)}}


__all__ = ["question_message_filter"]
