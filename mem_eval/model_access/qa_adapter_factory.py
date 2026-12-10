"""Build Answer/Judge adapters from the frozen evaluation memory config."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig, bool_from_config
from mem_eval.model_access.llm_stage import LLMStage, resolve_stage_policy


def build_qa_adapters(
    memory_payload: Mapping[str, Any],
    *,
    timeout_seconds: float,
    audit_file: Path | None = None,
) -> tuple[LLMAdapter, LLMAdapter]:
    globals_config = memory_payload.get("globals", {})
    if not isinstance(globals_config, Mapping):
        raise ValueError("memory config globals must be a mapping")
    model = os.getenv("ANSWER_JUDGE_MODEL") or os.getenv("JUDGE_MODEL")
    base_url = os.getenv("JUDGE_BASE_URL")
    api_key = os.getenv("JUDGE_API_KEY")
    if not model or not base_url or not api_key:
        raise ValueError("answer/judge model, base URL, and local API key are required")
    thinking_raw = os.getenv("ANSWER_JUDGE_THINKING_ENABLED")
    if thinking_raw is None:
        raise ValueError("ANSWER_JUDGE_THINKING_ENABLED is required")
    thinking = bool_from_config(thinking_raw, name="ANSWER_JUDGE_THINKING_ENABLED")
    reasoning = os.getenv("ANSWER_JUDGE_REASONING_EFFORT")
    reasoning = reasoning.strip() if reasoning is not None else None
    if not thinking and reasoning:
        raise ValueError("ANSWER_JUDGE_REASONING_EFFORT must be empty when thinking is disabled")
    token_limit = bool_from_config(
        globals_config.get("llm_token_limit_enabled", False),
        name="llm_token_limit_enabled",
    )
    answer = LLMAdapter(
        LLMAdapterConfig(
            stage=LLMStage.ANSWER,
            model=model,
            base_url=base_url,
            api_key=api_key,
            policy=resolve_stage_policy(
                LLMStage.ANSWER,
                globals_config.get,
                attempt_timeout_override=timeout_seconds,
            ).call,
            default_temperature=0.0,
            default_max_tokens=int(os.getenv("ANSWER_MAX_TOKENS", "16384")),
            token_limit_enabled=token_limit,
            reasoning_effort=reasoning or None,
            thinking_enabled=thinking,
            audit_file=audit_file,
        )
    )
    judge = LLMAdapter(
        LLMAdapterConfig(
            stage=LLMStage.JUDGE,
            model=model,
            base_url=base_url,
            api_key=api_key,
            policy=resolve_stage_policy(
                LLMStage.JUDGE,
                globals_config.get,
                attempt_timeout_override=timeout_seconds,
            ).call,
            default_temperature=0.0,
            default_max_tokens=int(os.getenv("JUDGE_MAX_TOKENS", "4096")),
            token_limit_enabled=token_limit,
            reasoning_effort=reasoning or None,
            thinking_enabled=thinking,
            audit_file=audit_file,
        )
    )
    return answer, judge


__all__ = ["build_qa_adapters"]
