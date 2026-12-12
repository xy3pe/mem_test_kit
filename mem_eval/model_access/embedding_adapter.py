"""SUT embedding facade with explicit batching and validation."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.embedder.base import Embedder

from mem_eval.model_access.common_call import (
    CallPolicy,
    HttpxTransport,
    current_model_call_context,
)
from mem_eval.model_access.embedding_call import EmbeddingCall, EmbeddingCallConfig
from mem_eval.model_access.embedding_request import EmbeddingRequest

transport_factory: Callable[[], Any] = HttpxTransport


@dataclass(frozen=True)
class EmbeddingAdapterConfig:
    """Typed configuration for constructing an explicit-batch ``EmbeddingAdapter``."""

    model: str
    base_url: str
    api_key: str
    dimension: int
    max_batch_size: int
    policy: CallPolicy
    send_dimensions: bool
    audit_file: Path | None = None

    def __post_init__(self) -> None:
        if self.dimension <= 0:
            raise ValueError("embedding dimension must be positive")
        if self.max_batch_size <= 0:
            raise ValueError("embedding max_batch_size must be positive")
        if not isinstance(self.send_dimensions, bool):
            raise ValueError("embedding send_dimensions must be a boolean")


class EmbeddingAdapter(Embedder):
    """Official SUT ``Embedder`` adapter delegating batches to ``EmbeddingCall``."""

    def __init__(
        self,
        config: EmbeddingAdapterConfig,
        *,
        transport: Any | None = None,
    ) -> None:
        self._config = config
        self._transport = transport or transport_factory()
        raw_audit = os.getenv("LME_CLIENT_API_AUDIT_PATH", "").strip()
        self._audit_file = config.audit_file or (Path(raw_audit) if raw_audit else None)

    def plugin_type(self) -> PluginType:
        _ = self
        return PluginType.EMBEDDER

    def health(self) -> None:
        _ = self
        return None

    def dimension(self) -> int:
        return self._config.dimension

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        call_config = EmbeddingCallConfig(
            endpoint=self._config.base_url,
            api_key=self._config.api_key,
            policy=self._config.policy,
            audit_file=self._audit_file,
        )
        for start in range(0, len(texts), self._config.max_batch_size):
            batch = texts[start : start + self._config.max_batch_size]
            request = EmbeddingRequest(
                model=self._config.model,
                inputs=tuple(batch),
                dimensions=self._config.dimension if self._config.send_dimensions else None,
                expected_dimensions=self._config.dimension,
            )
            result = EmbeddingCall(call_config, transport=self._transport).execute(
                request,
                current_model_call_context(),
            )
            vectors.extend(result.vectors)
        return vectors


__all__ = ["EmbeddingAdapter", "EmbeddingAdapterConfig"]
