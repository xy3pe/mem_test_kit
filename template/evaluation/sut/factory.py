"""Static assembly for the three supported memory systems."""

from __future__ import annotations

from ..control.sut_config import SUTRuntimeConfig
from .http_client import HTTPMemorySUT
from .protocol import MemorySUT


def build_memory_sut(config: SUTRuntimeConfig) -> MemorySUT:
    client = HTTPMemorySUT(
        config.base_url,
        token=config.token(),
        timeout_seconds=config.timeout_seconds,
    )
    from dataclasses import asdict
    if client.describe().get("spec") != asdict(config.spec):
        raise ValueError("native SUT identity differs from frozen SUT config")
    return client


__all__ = ["build_memory_sut"]
