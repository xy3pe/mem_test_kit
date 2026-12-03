"""Translate the benchmark question clock into a public MemoryAPI search predicate."""

from datetime import datetime

from jiuwen_memory.common.time_utils import epoch_ms

from ..benchmark.longmemeval_adapter import parse_longmemeval_datetime


def question_message_filter(source_id: str, question_time: str | None) -> dict | None:
    # LoCoMo Refined uses the first session's date as a prompt reference for the whole dialogue.
    if source_id == "locomo_refined" or not question_time:
        return None
    try:
        cutoff = datetime.fromisoformat(question_time.strip())
    except ValueError as exc:
        cutoff = parse_longmemeval_datetime(question_time) if source_id == "longmemeval" else None
        if cutoff is None:
            raise ValueError(f"Invalid {source_id} question_time: {question_time!r}") from exc
    return {"t_message": {"lte": epoch_ms(cutoff)}}
