"""Explicit LLM stages, attempt policies, and response-shape checks."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .common_call import CallPolicy


class LLMStage(str, Enum):
    EXTRACT = "extract"
    DEDUP_SINGLE = "dedup.single"
    DEDUP_BATCH = "dedup.batch"
    MERGE = "merge"
    QUERY_REWRITE = "query_rewrite"
    ANSWER = "answer"
    JUDGE = "judge"


@dataclass(frozen=True)
class StagePolicy:
    stage: LLMStage
    profile: str
    call: CallPolicy


_STAGE_PROFILE = {
    LLMStage.EXTRACT: "construction",
    LLMStage.DEDUP_SINGLE: "construction",
    LLMStage.DEDUP_BATCH: "construction",
    LLMStage.MERGE: "construction",
    LLMStage.QUERY_REWRITE: "query_rewrite",
    LLMStage.ANSWER: "qa",
    LLMStage.JUDGE: "qa",
}

_STAGE_CACHE_PROFILE = {
    LLMStage.EXTRACT: "extract-v1",
    LLMStage.DEDUP_SINGLE: "dedup-single-v1",
    LLMStage.DEDUP_BATCH: "dedup-batch-v1",
    LLMStage.MERGE: "exact-chat-v1",
    LLMStage.QUERY_REWRITE: "exact-chat-v1",
    LLMStage.ANSWER: "exact-chat-v1",
    LLMStage.JUDGE: "exact-chat-v1",
}


def cache_profile_for_stage(stage: LLMStage) -> str:
    return _STAGE_CACHE_PROFILE.get(stage, "")


def parse_stage(raw: str) -> LLMStage:
    if not isinstance(raw, str) or not raw:
        raise ValueError("LLM stage must be a non-empty string")
    try:
        return LLMStage(raw)
    except ValueError as exc:
        allowed = ", ".join(stage.value for stage in LLMStage)
        raise ValueError(f"unknown LLM stage {raw!r}; expected one of {allowed}") from exc


def resolve_stage_policy(
    stage: LLMStage,
    get: Callable[[str, object], object],
    *,
    attempt_timeout_override: float | None = None,
    deadline_override: float | None = None,
    max_attempts_override: int | None = None,
) -> StagePolicy:
    profile = _STAGE_PROFILE[stage]
    if profile == "construction":
        prefix = "construction_llm"
        default_attempts = 4
    elif profile == "query_rewrite":
        prefix = "query_rewrite_llm"
        default_attempts = 1
    else:
        prefix = "qa_llm"
        default_attempts = 6
    backoff_key = f"{prefix}_backoff_seconds"
    raw_backoff = get(backoff_key, (1.0, 2.0, 4.0, 8.0))
    if not isinstance(raw_backoff, (list, tuple)):
        raise ValueError(f"{backoff_key} must be a list or tuple")
    policy = CallPolicy(
        max_attempts=int(
            max_attempts_override
            if max_attempts_override is not None
            else get(f"{prefix}_max_attempts", default_attempts)
        ),
        deadline_seconds=float(
            deadline_override
            if deadline_override is not None
            else get(f"{prefix}_deadline_seconds", 1800.0)
        ),
        attempt_timeout_seconds=float(
            attempt_timeout_override
            if attempt_timeout_override is not None
            else get(f"{prefix}_attempt_timeout_seconds", 600.0)
        ),
        empty_output_max_attempts=(
            1
            if profile == "query_rewrite"
            else int(get("empty_output_max_attempts", 2))
        ),
        backoff_seconds=tuple(float(item) for item in raw_backoff),
    )
    return StagePolicy(stage=stage, profile=profile, call=policy)


def protocol_issue(stage: LLMStage, content: str) -> str:
    text = content.strip()
    if not text:
        return "empty_output"
    if stage == LLMStage.MERGE:
        return ""
        return ""
    if stage in {
        LLMStage.EXTRACT,
        LLMStage.DEDUP_SINGLE,
        LLMStage.DEDUP_BATCH,
    }:
        parsed = _first_json_value(text)
        if parsed is None:
            return "invalid_json"
        if stage == LLMStage.DEDUP_SINGLE and not isinstance(parsed, dict):
            return "expected_json_object"
        if stage == LLMStage.DEDUP_BATCH and not isinstance(parsed, list):
            return "expected_json_array"
        if stage == LLMStage.EXTRACT and not isinstance(parsed, (dict, list)):
            return "expected_json_object_or_array"
    return ""


def _first_json_value(text: str) -> object | None:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    decoder = json.JSONDecoder()
    start = 0
    while True:
        positions = [
            position
            for position in (cleaned.find("[", start), cleaned.find("{", start))
            if position >= 0
        ]
        if not positions:
            return None
        start = min(positions)
        try:
            value, _ = decoder.raw_decode(cleaned, start)
            return value
        except json.JSONDecodeError:
            start += 1
