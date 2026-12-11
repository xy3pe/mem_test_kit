"""Canonical embedding request payload and stable input identity."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EmbeddingRequest:
    """Immutable embedding batch request with deterministic SHA-256 identity."""

    model: str
    inputs: tuple[str, ...]
    dimensions: int | None = None
    expected_dimensions: int | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model:
            raise ValueError("embedding model must be a non-empty string")
        if not self.inputs or any(not isinstance(item, str) for item in self.inputs):
            raise ValueError("embedding inputs must be a non-empty string sequence")
        if self.dimensions is not None and self.dimensions <= 0:
            raise ValueError("embedding dimensions must be positive")
        if self.expected_dimensions is not None and self.expected_dimensions <= 0:
            raise ValueError("expected embedding dimensions must be positive")

    def canonical_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "input": list(self.inputs),
        }
        if self.dimensions is not None:
            payload["dimensions"] = self.dimensions
        for key, value in self.extra.items():
            if value is None or key in payload:
                continue
            payload[str(key)] = value
        return payload

    def sha256(self) -> str:
        encoded = json.dumps(
            self.canonical_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


__all__ = ["EmbeddingRequest"]
