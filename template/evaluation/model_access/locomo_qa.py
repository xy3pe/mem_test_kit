"""LoCoMo Answer/Judge facade with explicit, fail-closed stage dispatch."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from jiuwen_memory_entry.core.config_loader import load_layer

from .common_call import ModelCallContext, model_call_boundary
from .llm_adapter import LLMAdapter, bool_from_config
from .llm_stage import LLMStage, resolve_stage_policy


class LoCoMoQAFacade:
    """Route the baseline runner's generate/validate phases to separate stages."""

    def __init__(
        self,
        *,
        answer: Any,
        judge: Any,
        phase_getter: Callable[[], str | None],
        result_observer: Callable[[Any], None] | None = None,
        model_name: str = "",
        base_url: str = "",
    ) -> None:
        self._answer = answer
        self._judge = judge
        self._phase_getter = phase_getter
        self._result_observer = result_observer
        self._fallback_model = model_name
        self._fallback_base_url = base_url

    @classmethod
    def from_config(
        cls,
        *,
        config_path: str | Path,
        phase_getter: Callable[[], str | None],
        result_observer: Callable[[Any], None] | None = None,
        model_name: str = "",
        base_url: str = "",
        default_temperature: float = 0.01,
        default_max_tokens: int = 4096,
        **_: object,
    ) -> "LoCoMoQAFacade":
        reasoning_effort = _reasoning_effort_from_environment()
        thinking_enabled = _thinking_enabled_from_environment()
        if not thinking_enabled and reasoning_effort is not None:
            raise ValueError(
                "ANSWER_JUDGE_REASONING_EFFORT must be empty when "
                "ANSWER_JUDGE_THINKING_ENABLED=false"
            )
        answer, judge = build_qa_adapters(
            config_path=config_path,
            default_temperature=default_temperature,
            default_max_tokens=default_max_tokens,
            answer_judge_reasoning_effort=reasoning_effort,
            answer_judge_thinking_enabled=thinking_enabled,
            timeout_seconds=_timeout_from_environment(),
        )
        return cls(
            answer=answer,
            judge=judge,
            phase_getter=phase_getter,
            result_observer=result_observer,
            model_name=model_name or answer._model,
            base_url=base_url or answer._base_url,
        )

    def plugin_type(self):
        return self._answer.plugin_type()

    def health(self) -> None:
        return None

    def chat(self, messages: list[object], **options: object) -> str:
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
                return result.content
            return adapter.chat(messages, **options)

    def _adapter_for_phase(self):
        phase = self._phase_getter()
        if phase == "generate":
            return self._answer
        if phase == "validate":
            return self._judge
        raise RuntimeError(
            f"unknown LoCoMo QA phase {phase!r}; expected 'generate' or 'validate'"
        )


def build_qa_adapters(
    *,
    config_path: str | Path,
    default_temperature: float,
    default_max_tokens: int,
    answer_judge_reasoning_effort: str | None,
    answer_judge_thinking_enabled: bool,
    timeout_seconds: float | None,
) -> tuple[LLMAdapter, LLMAdapter]:
    """Build isolated ANSWER and JUDGE adapters from the effective SUT config."""

    layer = load_layer(str(config_path))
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

    common = {
        "model": get_value("llm_model"),
        "base_url": get_value("llm_base_url"),
        "api_key": get_value("llm_api_key"),
        "default_temperature": float(default_temperature),
        "default_max_tokens": int(default_max_tokens),
        "token_limit_enabled": bool_from_config(
            globals_config.get("llm_token_limit_enabled", False),
            name="llm_token_limit_enabled",
        ),
        "reasoning_effort": answer_judge_reasoning_effort,
        "thinking_enabled": answer_judge_thinking_enabled,
    }
    answer = LLMAdapter(
        stage=LLMStage.ANSWER,
        policy=resolve_stage_policy(
            LLMStage.ANSWER,
            globals_config.get,
            attempt_timeout_override=timeout_seconds,
        ).call,
        **common,
    )
    judge = LLMAdapter(
        stage=LLMStage.JUDGE,
        policy=resolve_stage_policy(
            LLMStage.JUDGE,
            globals_config.get,
            attempt_timeout_override=timeout_seconds,
        ).call,
        **common,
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
