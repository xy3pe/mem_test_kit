"""MemorySUT protocol shared by in-process and service-backed systems."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from mem_eval.common.contracts.sut import (
    AddRequest,
    IngestReceipt,
    SearchRequest,
    SearchResult,
    StoreStatus,
    SUTScope,
    SUTSpec,
)
from mem_eval.common.contracts.sut_observation import SUTObservation


class MemorySUT(Protocol):
    """Protocol shared by HTTP-backed and native memory-system implementations."""

    def create(self, scope: SUTScope) -> StoreStatus: ...
    def describe(self) -> Mapping[str, Any]: ...
    def add(self, request: AddRequest) -> IngestReceipt: ...
    def seal(self, store_id: str) -> StoreStatus: ...
    def status(self, store_id: str) -> StoreStatus: ...
    def search(self, request: SearchRequest) -> SearchResult: ...
    def observations(
        self,
        store_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> Sequence[SUTObservation]: ...
    def delete(self, store_id: str) -> None: ...
    def close(self) -> None: ...


class SUTRuntimeConfigLike(Protocol):
    """Minimal runtime configuration contract consumed by ``build_memory_sut``."""

    @property
    def spec(self) -> SUTSpec: ...

    @property
    def base_url(self) -> str: ...

    @property
    def timeout_seconds(self) -> float: ...

    def token(self) -> str: ...


__all__ = ["MemorySUT", "SUTRuntimeConfigLike"]
