"""Core domain Port protocols enabling offline unit tests with in-memory fakes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class GatewayResponse:
    """Minimal transport-agnostic HTTP response value object."""

    status_code: int
    headers: Mapping[str, str]
    body: bytes


@runtime_checkable
class GatewayClient(Protocol):
    """Port for issuing a single local proxy / upstream JSON request."""

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> GatewayResponse:
        """Issue one HTTP POST with JSON payload and return the raw response."""


@runtime_checkable
class SUTAdapter(Protocol):
    """Port abstracting a System Under Test (JiuwenMemory or third-party competitor)."""

    def add_messages(
        self,
        *,
        scope_id: str,
        messages: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any]:
        """Ingest one session or turn batch into the memory store."""

    def search(
        self,
        *,
        scope_id: str,
        query: str,
        top_k: int,
    ) -> Sequence[Mapping[str, Any]]:
        """Retrieve ranked memory units for ``query`` up to ``top_k``."""


@runtime_checkable
class BenchmarkSource(Protocol):
    """Port for loading canonical benchmark histories and queries."""

    source_id: str

    def list_history_ids(self) -> Sequence[str]:
        """Return deterministic ordered history identifiers."""

    def load_queries(self, history_id: str) -> Sequence[Mapping[str, Any]]:
        """Return canonical query payloads associated with ``history_id``."""


@runtime_checkable
class RunStorePort(Protocol):
    """Port abstracting RunStore job state persistence."""

    def upsert_job(self, job_id: str, payload: Mapping[str, Any]) -> None:
        """Persist or update job state."""

    def get_job(self, job_id: str) -> Mapping[str, Any] | None:
        """Return stored job state or None if absent."""

    def list_jobs(self, *, status: str | None = None) -> Sequence[Mapping[str, Any]]:
        """List jobs optionally filtered by status."""


@runtime_checkable
class ArtifactStorePort(Protocol):
    """Port abstracting content-addressed artifact storage."""

    def write_artifact(self, key: str, data: bytes) -> str:
        """Store artifact bytes and return its SHA-256 hex digest."""

    def read_artifact(self, key: str) -> bytes:
        """Load previously stored artifact bytes."""
