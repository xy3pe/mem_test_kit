"""SUT embedding facade with explicit batching and validation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.embedder.base import Embedder

from .common_call import CallPolicy, HttpxTransport, current_model_call_context
from .embedding_call import EmbeddingCall
from .embedding_request import EmbeddingRequest


class EmbeddingAdapter(Embedder):
    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        api_key: str,
        dimension: int,
        max_batch_size: int,
        policy: CallPolicy,
        send_dimensions: bool,
        transport: Any | None = None,
        audit_file: Path | None = None,
    ) -> None:
        if dimension <= 0:
            raise ValueError("embedding dimension must be positive")
        if max_batch_size <= 0:
            raise ValueError("embedding max_batch_size must be positive")
        if not isinstance(send_dimensions, bool):
            raise ValueError("embedding send_dimensions must be a boolean")
        self._model = model
        self._base_url = base_url
        self._api_key = api_key
        self._dimension = dimension
        self._max_batch_size = max_batch_size
        self._send_dimensions = send_dimensions
        self._policy = policy
        self._transport = transport or HttpxTransport()
        raw_audit = os.getenv("LME_CLIENT_API_AUDIT_PATH", "").strip()
        self._audit_file = audit_file or (Path(raw_audit) if raw_audit else None)

    def plugin_type(self) -> PluginType:
        return PluginType.EMBEDDER

    def health(self) -> None:
        return None

    def dimension(self) -> int:
        return self._dimension

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._max_batch_size):
            batch = texts[start : start + self._max_batch_size]
            request = EmbeddingRequest(
                model=self._model,
                inputs=tuple(batch),
                dimensions=self._dimension if self._send_dimensions else None,
                expected_dimensions=self._dimension,
            )
            result = EmbeddingCall(
                endpoint=self._base_url,
                api_key=self._api_key,
                policy=self._policy,
                transport=self._transport,
                audit_file=self._audit_file,
            ).execute(request, current_model_call_context())
            vectors.extend(result.vectors)
        return vectors
