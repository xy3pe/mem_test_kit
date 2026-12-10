"""LoCoMo Answer/Judge facade with explicit, fail-closed stage dispatch."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from mem_eval.model_access.common_call import ModelCallContext, model_call_boundary
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig, bool_from_config
from mem_eval.model_access.llm_stage import LLMStage, resolve_stage_policy


def _load_config_layer(config_path: str | Path) -> Mapping[str, Any]:
    try:
        from jiuwen_memory_entry.core.config_loader import load_layer

        loaded = load_layer(str(config_path))
    except ImportError:
        loaded = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(loaded, Mapping):
        raise ValueError("LoCoMo config must be a mapping")
    return loaded


@dataclass(frozen=True)
class LoCoMoQABuildOptions:
    """Configuration options for building isolated LoCoMo ANSWER/JUDGE adapters."""

    config_path: str | Path
    default_temperature: float = 0.01
    default_max_tokens: int = 4096
    answer_judge_reasoning_effort: str | None = None
    answer_judge_thinking_enabled: bool = True
    timeout_seconds: float | None = None


class LoCoMoQAFacade:
    """Route the baseline runner's generate/validate phases to separate stages."""

    def __init__(
        self,
        *,
        answer: Any,
        judge: Any,
        phase_getter: Callable[[], str | None],
        result_observer: Callable[[Any], None] | None = None,
        endpoint_info: tuple[str, str] = ("", ""),
    ) -> None:
        self._answer = answer
        self._judge = judge
        self._phase_getter = phase_getter
        self._result_observer = result_observer
        self._fallback_model, self._fallback_base_url = endpoint_info

    @classmethod
    def from_config(
        cls,
        config_path: str | Path,
        phase_getter: Callable[[], str | None],
        *,
        result_observer: Callable[[Any], None] | None = None,
        default_temperature: float = 0.01,
        default_max_tokens: int = 4096,
    ) -> LoCoMoQAFacade:
        reasoning_effort = _reasoning_effort_from_environment()
        thinking_enabled = _thinking_enabled_from_environment()
        if not thinking_enabled and reasoning_effort is not None:
            raise ValueError(
                "ANSWER_JUDGE_REASONING_EFFORT must be empty when "
                "ANSWER_JUDGE_THINKING_ENABLED=false"
            )
        answer, judge = build_qa_adapters(
            LoCoMoQABuildOptions(
                config_path=config_path,
                default_temperature=default_temperature,
                default_max_tokens=default_max_tokens,
                answer_judge_reasoning_effort=reasoning_effort,
                answer_judge_thinking_enabled=thinking_enabled,
                timeout_seconds=_timeout_from_environment(),
            )
        )
        return cls(
            answer=answer,
            judge=judge,
            phase_getter=phase_getter,
            result_observer=result_observer,
            endpoint_info=(answer.model, answer.base_url),
        )

    def plugin_type(self) -> Any:
        return self._answer.plugin_type()

    @staticmethod
    def health() -> None:
        return None

    def chat(self, messages: Sequence[object], **options: object) -> str:
        # Each LoCoMo cutoff is an independent model operation. Scope a real
        # content-filter rejection to this call so it cannot leak through the
        # ContextVar into later questions on the same worker thread.
        with model_call_boundary(ModelCallContext.from_environment()):
            adapter = self._adapter_for_phase()
            chat_result = getattr(adapter, "chat_result", None)
            if callable(chat_result):
                result = chat_result(messages, **options)
                if self._result_observer is not None:
                    self._result_observer(result)
                return str(result.content)
            return str(adapter.chat(messages, **options))

    def _adapter_for_phase(self) -> Any:
        phase = self._phase_getter()
        if phase == "generate":
            return self._answer
        if phase == "validate":
            return self._judge
        raise RuntimeError(f"unknown LoCoMo QA phase {phase!r}; expected 'generate' or 'validate'")


def build_qa_adapters(options: LoCoMoQABuildOptions) -> tuple[LLMAdapter, LLMAdapter]:
    """Build isolated ANSWER and JUDGE adapters from the effective SUT config."""
    layer = _load_config_layer(options.config_path)
    raw = layer.get("memory_api", layer)
    if not isinstance(raw, Mapping):
        raise ValueError("LoCoMo memory_api config must be a mapping")
    globals_config = raw.get("globals", {})
    if not isinstance(globals_config, Mapping):
        raise ValueError("LoCoMo memory_api.globals must be a mapping")

    def get_value(name: str) -> str:
        value = globals_config.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"missing required configuration: {name}")
        return value.strip()

    model = get_value("llm_model")
    base_url = get_value("llm_base_url")
    api_key = get_value("llm_api_key")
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
                attempt_timeout_override=options.timeout_seconds,
            ).call,
            default_temperature=float(options.default_temperature),
            default_max_tokens=int(options.default_max_tokens),
            token_limit_enabled=token_limit,
            reasoning_effort=options.answer_judge_reasoning_effort,
            thinking_enabled=options.answer_judge_thinking_enabled,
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
                attempt_timeout_override=options.timeout_seconds,
            ).call,
            default_temperature=float(options.default_temperature),
            default_max_tokens=int(options.default_max_tokens),
            token_limit_enabled=token_limit,
            reasoning_effort=options.answer_judge_reasoning_effort,
            thinking_enabled=options.answer_judge_thinking_enabled,
        )
    )
    return answer, judge


def _reasoning_effort_from_environment() -> str | None:
    """Preserve the baseline runner's implicit low effort when unset."""
    raw = os.getenv("ANSWER_JUDGE_REASONING_EFFORT")
    if raw is None:
        return "low"
    return raw.strip() or None


def _thinking_enabled_from_environment() -> bool:
    raw = os.getenv("ANSWER_JUDGE_THINKING_ENABLED", "true")
    return bool_from_config(raw, name="ANSWER_JUDGE_THINKING_ENABLED")


def _timeout_from_environment() -> float | None:
    raw = os.getenv("LLM_TIMEOUT", "").strip()
    if not raw:
        return None
    parsed = float(raw)
    if parsed <= 0:
        raise ValueError("LLM_TIMEOUT must be positive")
    return parsed


__all__ = ["LoCoMoQABuildOptions", "LoCoMoQAFacade", "build_qa_adapters"]
