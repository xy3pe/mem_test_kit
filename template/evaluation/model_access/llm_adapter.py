"""SUT and QA-facing LLM facade with an explicit stage."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .common_call import (
    CallPolicy,
    ContentPolicyRejected,
    HttpxTransport,
    content_policy_was_blocked,
    current_model_call_context,
)
from .llm_call import LLMCall, LLMResult
from .llm_request import LLMRequest, messages_from_chat_messages
from .llm_stage import LLMStage, parse_stage
from .source_id_normalization import normalize_source_id_messages


class LLMAdapter:
    """Build the final payload, execute business retries, and return assistant text."""

    def __init__(
        self,
        *,
        stage: LLMStage | str,
        model: str,
        base_url: str,
        api_key: str,
        policy: CallPolicy,
        default_temperature: float = 0.0,
        default_max_tokens: int = 4096,
        token_limit_enabled: bool = False,
        reasoning_effort: str | None = None,
        thinking_enabled: bool = True,
        normalize_extract_source_ids: bool = False,
        transport: Any | None = None,
        audit_file: Path | None = None,
    ) -> None:
        self._stage = parse_stage(stage.value if isinstance(stage, LLMStage) else stage)
        self._model = model
        self._base_url = base_url
        self._api_key = api_key
        self._policy = policy
        self._default_temperature = default_temperature
        self._default_max_tokens = default_max_tokens
        self._token_limit_enabled = token_limit_enabled
        self._reasoning_effort = reasoning_effort
        if not isinstance(thinking_enabled, bool):
            raise ValueError("thinking_enabled must be boolean")
        self._thinking_enabled = thinking_enabled
        if not isinstance(normalize_extract_source_ids, bool):
            raise ValueError("normalize_extract_source_ids must be boolean")
        self._normalize_extract_source_ids = normalize_extract_source_ids
        self._transport = transport or HttpxTransport()
        self._audit_file = audit_file or _audit_file_from_environment()

    @property
    def stage(self) -> LLMStage:
        return self._stage

    def plugin_type(self):
        from jiuwen_memory.common.base import PluginType

        return PluginType.LLM

    def health(self) -> None:
        # Runtime readiness is owned by the Gateway health endpoint. A synthetic
        # chat here would create an unreported model call outside the stage contract.
        return None

    def chat_result(self, messages: list[object], **options: object) -> LLMResult:
        if content_policy_was_blocked():
            raise ContentPolicyRejected(
                "sample is already blocked by upstream content policy"
            )
        temperature = options.pop("temperature", self._default_temperature)
        requested_max_tokens = options.pop("max_tokens", self._default_max_tokens)
        max_tokens = (
            int(requested_max_tokens) if self._token_limit_enabled else None
        )
        extra = {str(key): value for key, value in options.items()}
        if (
            self._stage == LLMStage.EXTRACT
            and os.getenv("EXTRACT_JSON_RESPONSE_MODE", "false").strip().lower()
            in {"true", "1", "yes", "on"}
        ):
            extra["response_format"] = {"type": "json_object"}
        reasoning_effort = self._reasoning_effort
        if not self._thinking_enabled:
            if self._model.casefold().startswith("qwen"):
                extra["enable_thinking"] = False
                reasoning_effort = None
            else:
                if self._model.strip().casefold() == "glm-5.2":
                    # The provider requires the literal extra_body field. The
                    # OpenAI SDK path needs an additional envelope around it.
                    extra["extra_body"] = {
                        "thinking": {"type": "disabled"}
                    }
                    reasoning_effort = None
                else:
                    extra["thinking"] = {"type": "disabled"}
                    reasoning_effort = self._reasoning_effort
        normalized_messages = messages_from_chat_messages(messages)
        source_ids = None
        cache_profile = None
        response_check = None
        if self._normalize_extract_source_ids and self._stage == LLMStage.EXTRACT:
            normalized_messages, source_ids = normalize_source_id_messages(
                normalized_messages
            )
            if source_ids.source_count:
                cache_profile = "exact-chat-v1"
                response_check = source_ids.response_issue
        request = LLMRequest(
            model=self._model,
            messages=normalized_messages,
            reasoning_effort=reasoning_effort,
            temperature=(
                float(temperature) if temperature is not None else None
            ),
            max_tokens=max_tokens,
            extra=extra,
        )
        result = LLMCall(
            endpoint=self._base_url,
            api_key=self._api_key,
            stage=self._stage,
            policy=self._policy,
            transport=self._transport,
            audit_file=self._audit_file,
            cache_profile=cache_profile,
            response_check=response_check,
            retry_protocol_issue=response_check is not None,
        ).execute(request, current_model_call_context())
        if source_ids is None or not source_ids.source_count:
            return result
        return LLMResult(
            content=source_ids.restore(result.content),
            usage=result.usage,
            correlation_id=result.correlation_id,
            cache_status=result.cache_status,
            attempts=result.attempts,
        )

    def chat(self, messages: list[object], **options: object) -> str:
        return self.chat_result(messages, **options).content


def _audit_file_from_environment() -> Path | None:
    raw = os.getenv("LME_CLIENT_API_AUDIT_PATH", "").strip()
    return Path(raw) if raw else None


def call_policy_from_mapping(
    get: Any,
    profile: str,
) -> CallPolicy:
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
            float(item)
            for item in get(f"{prefix}_backoff_seconds", (1.0, 2.0, 4.0, 8.0))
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
    parsed = int(value)
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _positive_float(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive number")
    parsed = float(value)
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive number")
    return parsed
