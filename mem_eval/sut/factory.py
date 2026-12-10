"""Static assembly for HTTP-backed memory systems."""

from __future__ import annotations

from dataclasses import asdict

from mem_eval.sut.http_client import HTTPMemorySUT
from mem_eval.sut.protocol import MemorySUT, SUTRuntimeConfigLike


def build_memory_sut(config: SUTRuntimeConfigLike) -> MemorySUT:
    """Instantiate an ``HTTPMemorySUT`` client and verify its identity matches ``config.spec``."""
    client = HTTPMemorySUT(
        config.base_url,
        token=config.token(),
        timeout_seconds=config.timeout_seconds,
    )
    if client.describe().get("spec") != asdict(config.spec):
        raise ValueError("native SUT identity differs from frozen SUT config")
    return client


__all__ = ["build_memory_sut"]
