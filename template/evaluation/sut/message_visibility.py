"""Translate the benchmark question clock into a public MemoryAPI search predicate."""

from datetime import datetime

from jiuwen_memory.common.time_utils import epoch_ms

# Sources whose question_time is only a prompt reference date rather than a shared-timeline
# visibility cutoff:
# - locomo_refined: uses the first session's date as a prompt anchor for the whole dialogue.
# - longmemeval: every question already has an isolated per-question haystack history whose
#   sessions precede the question by construction, and its synthetic question_date HH:MM can
#   fall earlier on the same day than ground-truth haystack answer sessions.
_PROMPT_ONLY_TIME_SOURCES = frozenset({"locomo_refined", "longmemeval"})


def question_message_filter(source_id: str, question_time: str | None) -> dict | None:
    if source_id in _PROMPT_ONLY_TIME_SOURCES or not question_time:
        return None
    try:
        cutoff = datetime.fromisoformat(question_time.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid {source_id} question_time: {question_time!r}") from exc
    return {"t_message": {"lte": epoch_ms(cutoff)}}
