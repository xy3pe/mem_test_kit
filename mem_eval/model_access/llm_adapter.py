"""SUT and QA-facing LLM facade with an explicit stage."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from mem_eval.model_access.common_call import (
    CallPolicy,
    ContentPolicyRejected,
    HttpxTransport,
    content_policy_was_blocked,
    current_model_call_context,
)
from mem_eval.model_access.llm_call import LLMCall, LLMCallConfig, LLMResult
from mem_eval.model_access.llm_request import LLMRequest, messages_from_chat_messages
from mem_eval.model_access.llm_stage import STRUCTURED_PROTOCOL_STAGES, LLMStage, parse_stage

call_factory: type[LLMCall] = LLMCall


@dataclass(frozen=True)
class LLMAdapterConfig:
    """Typed configuration for constructing an explicit-stage ``LLMAdapter``."""

    stage: LLMStage | str
    model: str
    base_url: str
    api_key: str
    policy: CallPolicy
    default_temperature: float = 0.0
    default_max_tokens: int = 4096
    token_limit_enabled: bool = False
    reasoning_effort: str | None = None
    thinking_enabled: bool = True
    audit_file: Path | None = None
    retry_protocol_issue: bool | None = None


class LLMAdapter:
    """Build the final payload, execute business retries, and return assistant text."""

    def __init__(self, config: LLMAdapterConfig, *, transport: Any | None = None) -> None:
        raw_stage = config.stage.value if isinstance(config.stage, LLMStage) else config.stage
        self._stage = parse_stage(raw_stage)
        self._model = config.model
        self._base_url = config.base_url
        self._api_key = config.api_key
        self._policy = config.policy
        self._default_temperature = config.default_temperature
        self._default_max_tokens = config.default_max_tokens
        self._token_limit_enabled = config.token_limit_enabled
        self._reasoning_effort = config.reasoning_effort
        if not isinstance(config.thinking_enabled, bool):
            raise ValueError("thinking_enabled must be boolean")
        self._thinking_enabled = config.thinking_enabled
        self._transport = transport or HttpxTransport()
        self._audit_file = config.audit_file or _audit_file_from_environment()
        if config.retry_protocol_issue is None:
            self._retry_protocol_issue = (
                self._stage in STRUCTURED_PROTOCOL_STAGES and self._policy.max_attempts > 1
            )
        else:
            if not isinstance(config.retry_protocol_issue, bool):
                raise ValueError("retry_protocol_issue must be boolean or None")
            self._retry_protocol_issue = config.retry_protocol_issue

    @property
    def stage(self) -> LLMStage:
        return self._stage

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url(self) -> str:
        return self._base_url

    @staticmethod
    def plugin_type() -> Any:
        from jiuwen_memory.common.base import PluginType

        return PluginType.LLM

    @staticmethod
    def health() -> None:
        # Runtime readiness is owned by the Gateway health endpoint. A synthetic
        # chat here would create an unreported model call outside the stage contract.
        return None

    def chat_result(self, messages: Sequence[object], **options: object) -> LLMResult:
        if content_policy_was_blocked():
            raise ContentPolicyRejected("sample is already blocked by upstream content policy")
        temperature = options.pop("temperature", self._default_temperature)
        requested_max_tokens = options.pop("max_tokens", self._default_max_tokens)
        max_tokens = (
            int(cast(str | float | int, requested_max_tokens))
            if self._token_limit_enabled
            else None
        )
        extra: dict[str, Any] = {str(key): value for key, value in options.items()}
        if self._stage == LLMStage.EXTRACT and os.getenv(
            "EXTRACT_JSON_RESPONSE_MODE", "false"
        ).strip().lower() in {"true", "1", "yes", "on"}:
            extra["response_format"] = {"type": "json_object"}
        reasoning_effort = self._apply_thinking_options(extra)
        request = LLMRequest(
            model=self._model,
            messages=messages_from_chat_messages(messages),
            reasoning_effort=reasoning_effort,
            temperature=float(temperature) if temperature is not None else None,  # type: ignore[arg-type]
            max_tokens=max_tokens,
            extra=extra,
        )
        call_config = LLMCallConfig(
            endpoint=self._base_url,
            api_key=self._api_key,
            stage=self._stage,
            policy=self._policy,
            audit_file=self._audit_file,
            retry_protocol_issue=self._retry_protocol_issue,
        )
        return call_factory(call_config, transport=self._transport).execute(
            request,
            current_model_call_context(),
        )

    def _apply_thinking_options(self, extra: dict[str, Any]) -> str | None:
        reasoning_effort = self._reasoning_effort
        if not self._thinking_enabled:
            if self._model.casefold().startswith("qwen"):
                extra["enable_thinking"] = False
                return None
            if self._model.strip().casefold() == "glm-5.2":
                extra["extra_body"] = {"thinking": {"type": "disabled"}}
                return None
            extra["thinking"] = {"type": "disabled"}
        return reasoning_effort

    def chat(self, messages: Sequence[object], **options: object) -> str:
        return self.chat_result(messages, **options).content


def _audit_file_from_environment() -> Path | None:
    raw = os.getenv("LME_CLIENT_API_AUDIT_PATH", "").strip()
    return Path(raw) if raw else None


def call_policy_from_mapping(get: Any, profile: str) -> CallPolicy:
    prefix = "construction_llm" if profile == "construction" else "qa_llm"
    return CallPolicy(
        max_attempts=_positive_int(
            get(f"{prefix}_max_attempts", 4 if profile == "construction" else 6),
            f"{prefix}_max_attempts",
        ),
        deadline_seconds=_positive_float(
            get(f"{prefix}_deadline_seconds", 1800.0),
            f"{prefix}_deadline_seconds",
        ),
        attempt_timeout_seconds=_positive_float(
            get(f"{prefix}_attempt_timeout_seconds", 600.0),
            f"{prefix}_attempt_timeout_seconds",
        ),
        empty_output_max_attempts=_positive_int(
            get("empty_output_max_attempts", 2),
            "empty_output_max_attempts",
        ),
        backoff_seconds=tuple(
            float(item) for item in get(f"{prefix}_backoff_seconds", (1.0, 2.0, 4.0, 8.0))
        ),
    )


def bool_from_config(value: object, *, name: str) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean, got {value!r}")


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    parsed = int(cast(str | float | int, value))
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _positive_float(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive number")
    parsed = float(value)  # type: ignore[arg-type]
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive number")
    return parsed


__all__ = [
    "LLMAdapter",
    "LLMAdapterConfig",
    "bool_from_config",
    "call_policy_from_mapping",
]
