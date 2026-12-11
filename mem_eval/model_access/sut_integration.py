"""Register evaluation-only SUT targets without changing the official kernel."""

from __future__ import annotations

from typing import Any

from jiuwen_memory.common.embedder.base import EmbedderProducer
from jiuwen_memory.common.llm.base import LlmProducer

from mem_eval.model_access import evolver_adapter as _evolver_adapter  # noqa: F401
from mem_eval.model_access.common_call import CallPolicy
from mem_eval.model_access.embedding_adapter import EmbeddingAdapter, EmbeddingAdapterConfig
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig, bool_from_config
from mem_eval.model_access.llm_stage import parse_stage, resolve_stage_policy


@LlmProducer.register("evaluation_llm")
def _build_llm(config: Any) -> LLMAdapter:
    stage = parse_stage(config.get("stage"))
    policy = resolve_stage_policy(stage, config.get)
    adapter_config = LLMAdapterConfig(
        stage=stage,
        model=_required(config, "llm_model"),
        base_url=_required(config, "llm_base_url"),
        api_key=_required(config, "llm_api_key"),
        policy=policy.call,
        default_temperature=float(config.get("llm_temperature", 0.0)),
        default_max_tokens=int(config.get("llm_max_tokens", 4096)),
        token_limit_enabled=bool_from_config(
            config.get("llm_token_limit_enabled", False),
            name="llm_token_limit_enabled",
        ),
        reasoning_effort=_optional(config.get("llm_reasoning_effort")),
        thinking_enabled=bool_from_config(
            config.get("llm_thinking_enabled", True),
            name="llm_thinking_enabled",
        ),
        retry_protocol_issue=(
            bool_from_config(config.get("retry_protocol_issue"), name="retry_protocol_issue")
            if config.get("retry_protocol_issue") is not None
            else None
        ),
    )
    return LLMAdapter(adapter_config)


@EmbedderProducer.register("evaluation_embedding")
def _build_embedding(config: Any) -> EmbeddingAdapter:
    policy = CallPolicy(
        max_attempts=_positive_int(
            config.get("embedding_max_attempts", 4),
            "embedding_max_attempts",
        ),
        deadline_seconds=_positive_float(
            config.get("embedding_deadline_seconds", 900.0),
            "embedding_deadline_seconds",
        ),
        attempt_timeout_seconds=_positive_float(
            config.get("embedding_attempt_timeout_seconds", 300.0),
            "embedding_attempt_timeout_seconds",
        ),
        empty_output_max_attempts=1,
        backoff_seconds=tuple(
            float(item) for item in config.get("embedding_backoff_seconds", (1.0, 2.0, 4.0, 8.0))
        ),
    )
    adapter_config = EmbeddingAdapterConfig(
        model=_required(config, "embedder_model"),
        base_url=_required(config, "embedder_base_url"),
        api_key=_required(config, "embedder_api_key"),
        dimension=_positive_int(config.get("embedder_dim"), "embedder_dim"),
        max_batch_size=_positive_int(config.get("embedder_max_batch", 64), "embedder_max_batch"),
        send_dimensions=bool_from_config(
            config.get("embedder_send_dimensions", True),
            name="embedder_send_dimensions",
        ),
        policy=policy,
    )
    return EmbeddingAdapter(adapter_config)


def install_evaluation_targets() -> None:
    """Importing this module performs registration; keep an explicit composition hook."""
    return None


def _required(config: Any, name: str) -> str:
    value = _optional(config.get(name))
    if value is None:
        raise ValueError(f"{name} must be configured")
    return value


def _optional(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    parsed = int(value)
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive number")
    parsed = float(value)
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive number")
    return parsed


__all__ = ["install_evaluation_targets"]
