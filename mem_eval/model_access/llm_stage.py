"""Explicit LLM stages, attempt policies, and response-shape checks."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import cast

from mem_eval.model_access.retry_policy import CallPolicy

LLM_CACHE_BYPASS_STAGES_ENV = "EVAL_LLM_CACHE_BYPASS_STAGES"
MINI8_LLM_CACHE_BYPASS_STAGES_ENV = "MINI8_LLM_CACHE_BYPASS_STAGES"


class LLMStage(str, Enum):
    """Explicit business stage for every chat-completion model call."""

    EXTRACT = "extract"
    DEDUP_SINGLE = "dedup.single"
    DEDUP_BATCH = "dedup.batch"
    MERGE = "merge"
    QUERY_REWRITE = "query_rewrite"
    ANSWER = "answer"
    JUDGE = "judge"


STRUCTURED_PROTOCOL_STAGES: frozenset[LLMStage] = frozenset(
    {
        LLMStage.EXTRACT,
        LLMStage.DEDUP_SINGLE,
        LLMStage.DEDUP_BATCH,
    }
)


@dataclass(frozen=True)
class StagePolicy:
    """Resolved attempt policy bound to one explicit LLM stage."""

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
    LLMStage.EXTRACT: "exact-chat-v1",
    LLMStage.DEDUP_SINGLE: "exact-chat-v1",
    LLMStage.DEDUP_BATCH: "exact-chat-v1",
    LLMStage.MERGE: "exact-chat-v1",
    LLMStage.QUERY_REWRITE: "exact-chat-v1",
    LLMStage.ANSWER: "exact-chat-v1",
    LLMStage.JUDGE: "exact-chat-v1",
}


def parse_cache_bypass_stages(
    raw: str | Iterable[LLMStage | str] | None,
) -> frozenset[LLMStage]:
    """Parse runtime-only per-stage LLM cache bypass overrides.

    Accepts a comma-separated string (e.g. ``"answer,judge"`` or ``"all"``) or
    an iterable of stage names / ``LLMStage`` values. Unknown stage names fail
    closed with ``ValueError``.
    """
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        tokens = [token.strip() for token in raw.split(",") if token.strip()]
    else:
        tokens = []
        for item in raw:
            if isinstance(item, LLMStage):
                tokens.append(item.value)
            elif isinstance(item, str):
                text = item.strip()
                if text:
                    tokens.append(text)
            else:
                raise ValueError(
                    f"cache bypass stage entry must be LLMStage or str, got {type(item).__name__}"
                )
    resolved: set[LLMStage] = set()
    for token in tokens:
        if token.lower() in {"all", "*"}:
            return frozenset(LLMStage)
        resolved.add(parse_stage(token))
    return frozenset(resolved)


def bypass_cache_stages_from_env(
    environ: Mapping[str, str] | None = None,
) -> frozenset[LLMStage]:
    """Read per-stage cache bypass policy from runtime environment.

    ``EVAL_LLM_CACHE_BYPASS_STAGES`` takes precedence (even if set to ``""``)
    over ``MINI8_LLM_CACHE_BYPASS_STAGES``. This is runtime operational policy
    and must never enter ``method_fingerprint``.
    """
    env = os.environ if environ is None else environ
    if LLM_CACHE_BYPASS_STAGES_ENV in env:
        return parse_cache_bypass_stages(env[LLM_CACHE_BYPASS_STAGES_ENV])
    if MINI8_LLM_CACHE_BYPASS_STAGES_ENV in env:
        return parse_cache_bypass_stages(env[MINI8_LLM_CACHE_BYPASS_STAGES_ENV])
    return frozenset()


def cache_profile_for_stage(
    stage: LLMStage,
    *,
    bypass_stages: str | Iterable[LLMStage | str] | None = None,
) -> str:
    bypassed = (
        bypass_cache_stages_from_env()
        if bypass_stages is None
        else parse_cache_bypass_stages(bypass_stages)
    )
    if stage in bypassed:
        return ""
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
    max_attempts_raw = (
        max_attempts_override
        if max_attempts_override is not None
        else get(f"{prefix}_max_attempts", default_attempts)
    )
    deadline_raw = (
        deadline_override
        if deadline_override is not None
        else get(f"{prefix}_deadline_seconds", 1800.0)
    )
    timeout_raw = (
        attempt_timeout_override
        if attempt_timeout_override is not None
        else get(f"{prefix}_attempt_timeout_seconds", 600.0)
    )
    empty_raw = 1 if profile == "query_rewrite" else get("empty_output_max_attempts", 2)
    policy = CallPolicy(
        max_attempts=int(cast(str | float | int, max_attempts_raw)),
        deadline_seconds=float(deadline_raw),  # type: ignore[arg-type]
        attempt_timeout_seconds=float(timeout_raw),  # type: ignore[arg-type]
        empty_output_max_attempts=int(cast(str | float | int, empty_raw)),
        backoff_seconds=tuple(float(item) for item in raw_backoff),
    )
    return StagePolicy(stage=stage, profile=profile, call=policy)


def protocol_issue(stage: LLMStage, content: str) -> str:
    text = content.strip()
    if not text:
        return "empty_output"
    if stage == LLMStage.MERGE:
        return ""
    if stage in STRUCTURED_PROTOCOL_STAGES:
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


__all__ = [
    "LLM_CACHE_BYPASS_STAGES_ENV",
    "MINI8_LLM_CACHE_BYPASS_STAGES_ENV",
    "STRUCTURED_PROTOCOL_STAGES",
    "LLMStage",
    "StagePolicy",
    "bypass_cache_stages_from_env",
    "cache_profile_for_stage",
    "parse_cache_bypass_stages",
    "parse_stage",
    "protocol_issue",
    "resolve_stage_policy",
]
