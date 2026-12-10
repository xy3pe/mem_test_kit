"""Canonical LLM request payload and stable input identity."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LLMRequest:
    """Immutable chat-completion request payload with deterministic SHA-256 identity."""

    model: str
    messages: tuple[dict[str, Any], ...]
    reasoning_effort: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model:
            raise ValueError("model must be a non-empty string")
        if not self.messages:
            raise ValueError("messages must not be empty")
        for message in self.messages:
            if not isinstance(message, dict):
                raise ValueError("messages must contain objects")
            if not isinstance(message.get("role"), str) or not message["role"]:
                raise ValueError("every message needs a non-empty role")
            if "content" not in message:
                raise ValueError("every message needs content")
        if self.reasoning_effort is not None and not str(self.reasoning_effort).strip():
            raise ValueError("reasoning_effort must not be empty")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive when enabled")

    def canonical_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(message) for message in self.messages],
        }
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if self.temperature is not None:
            payload["temperature"] = float(self.temperature)
        if self.max_tokens is not None:
            payload["max_tokens"] = int(self.max_tokens)
        for key, value in self.extra.items():
            if value is None or key in payload:
                continue
            payload[str(key)] = value
        return payload

    def canonical_json(self) -> str:
        return json.dumps(
            self.canonical_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def messages_from_chat_messages(messages: Sequence[object]) -> tuple[dict[str, Any], ...]:
    normalized: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, Mapping):
            role = message.get("role")
            content = message.get("content")
        else:
            role = getattr(message, "role", None)
            content = getattr(message, "content", None)
        if not isinstance(role, str) or not role:
            raise ValueError("chat message is missing a role")
        if content is None:
            raise ValueError("chat message is missing content")
        normalized.append({"role": role, "content": content})
    if not normalized:
        raise ValueError("chat messages must not be empty")
    return tuple(normalized)


__all__ = ["LLMRequest", "messages_from_chat_messages"]
