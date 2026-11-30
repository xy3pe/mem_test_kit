"""MemorySUT protocol shared by in-process and service-backed systems."""

from __future__ import annotations

from typing import Protocol, Sequence

from ..contracts.sut import (
    AddRequest,
    IngestReceipt,
    SUTScope,
    SearchRequest,
    SearchResult,
    StoreStatus,
)
from ..contracts.sut_observation import SUTObservation


class MemorySUT(Protocol):
    def create(self, scope: SUTScope) -> StoreStatus: ...
    def add(self, request: AddRequest) -> IngestReceipt: ...
    def seal(self, store_id: str) -> StoreStatus: ...
    def status(self, store_id: str) -> StoreStatus: ...
    def search(self, request: SearchRequest) -> SearchResult: ...
    def observations(self, store_id: str, *, after_sequence: int = 0, limit: int = 1000) -> Sequence[SUTObservation]: ...
    def delete(self, store_id: str) -> None: ...
    def close(self) -> None: ...


__all__ = ["MemorySUT"]
