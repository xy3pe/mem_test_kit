"""Canonical contracts for retained SUT memory stores and backend measurements."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mem_eval.common.contracts.serialization import (
    ContractError,
    canonical_sha256,
    require_nonnegative_int,
    require_sha256,
    require_text,
)


class MemoryStoreContractError(ContractError):
    """A memory store manifest or locator violates the persistence contract."""


class MeasurementStatus(str, Enum):
    MEASURED = "measured"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


class MemoryStoreStatus(str, Enum):
    INCLUDED = "included"
    EMPTY = "empty"
    INCOMPLETE = "incomplete"
    MISSING = "missing"


def _require_optional_nonnegative(value: int | None, name: str) -> None:
    if value is not None:
        require_nonnegative_int(value, name)


def _require_text_tuple(value: tuple[str, ...], name: str, exact: int | None = None) -> None:
    if not isinstance(value, tuple) or not value:
        raise MemoryStoreContractError(f"{name} must be a non-empty tuple")
    if exact is not None and len(value) != exact:
        raise MemoryStoreContractError(f"{name} must contain exactly {exact} entries")
    if len(value) != len(set(value)):
        raise MemoryStoreContractError(f"{name} cannot contain duplicates")
    for item in value:
        require_text(item, f"{name} entry")


def sanitize_backend_url(url: str) -> str:
    """Return a stable endpoint identity without credentials or secret query values."""
    require_text(url, "backend url")
    parsed = urlsplit(url)
    if not parsed.scheme:
        raise MemoryStoreContractError("backend url must include a scheme")
    hostname = parsed.hostname or ""
    if not hostname:
        raise MemoryStoreContractError("backend url must include a host")
    port = f":{parsed.port}" if parsed.port is not None else ""
    path = parsed.path.rstrip("/")
    safe_query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not any(marker in key.lower() for marker in ("key", "token", "secret", "password"))
    ]
    return urlunsplit(
        (
            parsed.scheme.lower(),
            f"{hostname.lower()}{port}",
            path,
            urlencode(sorted(safe_query)),
            "",
        )
    )


def make_memory_store_id(
    run_id: str,
    sample_id: int,
    sample_attempt: int,
    purpose: str,
) -> str:
    """Return deterministic SHA-256 identifier for a memory store allocation."""
    require_text(run_id, "run_id")
    require_nonnegative_int(sample_id, "sample_id")
    require_nonnegative_int(sample_attempt, "sample_attempt")
    require_text(purpose, "purpose")
    return canonical_sha256(
        {
            "schema_version": 1,
            "run_id": run_id,
            "sample_id": sample_id,
            "sample_attempt": sample_attempt,
            "purpose": purpose,
        }
    )


@dataclass(frozen=True)
class ScopeIdentity:
    org: str
    space: str
    user: str
    agent: str
    session: str

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if not isinstance(value, str):
                raise MemoryStoreContractError(f"scope {item.name} must be a string")

    @property
    def redis_prefix(self) -> str:
        dimensions = (self.org, self.space, self.user, self.agent, self.session)
        segments = [(value or "_").replace("/", "_").replace(":", "_") for value in dimensions]
        return ":".join(segments) + ":"


@dataclass(frozen=True)
class RedisMemoryLocator:
    url_identity: str
    database: int
    scope_prefix: str

    @property
    def connection_url(self) -> str:
        parsed = urlsplit(self.url_identity)
        return urlunsplit((parsed.scheme, parsed.netloc, f"/{self.database}", parsed.query, ""))

    def __post_init__(self) -> None:
        require_text(self.url_identity, "redis url_identity")
        require_nonnegative_int(self.database, "redis database")
        require_text(self.scope_prefix, "redis scope_prefix")
        if self.scope_prefix.startswith("/") or not self.scope_prefix.endswith(":"):
            raise MemoryStoreContractError(
                "redis scope_prefix must be a relative namespace ending in ':'"
            )


@dataclass(frozen=True)
class ElasticsearchMemoryLocator:
    endpoint_identity: str
    indexes: tuple[str, str, str]

    def __post_init__(self) -> None:
        require_text(self.endpoint_identity, "elasticsearch endpoint_identity")
        _require_text_tuple(self.indexes, "elasticsearch indexes", exact=3)


@dataclass(frozen=True)
class MilvusMemoryLocator:
    uri_identity: str
    collections: tuple[str, str, str]

    def __post_init__(self) -> None:
        require_text(self.uri_identity, "milvus uri_identity")
        _require_text_tuple(self.collections, "milvus collections", exact=3)


@dataclass(frozen=True)
class MemoryStoreAllocation:
    schema_version: int
    memory_store_id: str
    run_id: str
    sample_id: int
    sample_attempt: int
    purpose: str
    method_fingerprint: str
    created_at: str
    scope: ScopeIdentity
    redis: RedisMemoryLocator
    elasticsearch: ElasticsearchMemoryLocator
    milvus: MilvusMemoryLocator

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise MemoryStoreContractError("unsupported memory store schema_version")
        require_sha256(self.memory_store_id, "memory_store_id")
        require_text(self.run_id, "run_id")
        require_nonnegative_int(self.sample_id, "sample_id")
        require_nonnegative_int(self.sample_attempt, "sample_attempt")
        require_text(self.purpose, "purpose")
        require_sha256(self.method_fingerprint, "method_fingerprint")
        require_text(self.created_at, "created_at")
        if not isinstance(self.scope, ScopeIdentity):
            raise MemoryStoreContractError("scope must be ScopeIdentity")
        if not isinstance(self.redis, RedisMemoryLocator):
            raise MemoryStoreContractError("redis locator is required")
        if not isinstance(self.elasticsearch, ElasticsearchMemoryLocator):
            raise MemoryStoreContractError("elasticsearch locator is required")
        if not isinstance(self.milvus, MilvusMemoryLocator):
            raise MemoryStoreContractError("milvus locator is required")


@dataclass(frozen=True)
class BackendMeasurement:
    status: MeasurementStatus
    object_count: int | None
    storage_bytes: int | None
    source: str
    observed_at: str
    error: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.status, MeasurementStatus):
            raise MemoryStoreContractError("measurement status must be MeasurementStatus")
        _require_optional_nonnegative(self.object_count, "measurement object_count")
        _require_optional_nonnegative(self.storage_bytes, "measurement storage_bytes")
        require_text(self.source, "measurement source")
        require_text(self.observed_at, "measurement observed_at")
        if not isinstance(self.error, str):
            raise MemoryStoreContractError("measurement error must be a string")
        if self.status == MeasurementStatus.MEASURED:
            if self.object_count is None:
                raise MemoryStoreContractError("measured backend requires object_count")
        elif self.status == MeasurementStatus.UNSUPPORTED:
            if not self.error:
                raise MemoryStoreContractError("unsupported measurement requires a reason")
        elif not self.error:
            raise MemoryStoreContractError("failed measurement requires an error")


@dataclass(frozen=True)
class MemoryStoreMeasurements:
    redis: BackendMeasurement
    elasticsearch: BackendMeasurement
    milvus: BackendMeasurement

    def __post_init__(self) -> None:
        if not isinstance(self.redis, BackendMeasurement):
            raise MemoryStoreContractError("redis measurement is required")
        if not isinstance(self.elasticsearch, BackendMeasurement):
            raise MemoryStoreContractError("elasticsearch measurement is required")
        if not isinstance(self.milvus, BackendMeasurement):
            raise MemoryStoreContractError("milvus measurement is required")

    @property
    def total_count(self) -> int:
        return sum(item.object_count or 0 for item in (self.redis, self.elasticsearch, self.milvus))

    @property
    def measurable_bytes(self) -> int:
        return sum(
            item.storage_bytes or 0 for item in (self.redis, self.elasticsearch, self.milvus)
        )


@dataclass(frozen=True)
class MemoryStoreManifest:
    schema_version: int
    allocation: MemoryStoreAllocation
    sealed_at: str
    sut_commit: str
    adapter_contract_version: str
    expected_unit_ids: tuple[str, ...]
    expected_unit_count: int
    content_sha256: str
    index_manifest_sha256: str
    actual_unit_count: int
    measurements: MemoryStoreMeasurements

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise MemoryStoreContractError("unsupported sealed manifest schema_version")
        if not isinstance(self.allocation, MemoryStoreAllocation):
            raise MemoryStoreContractError("sealed manifest requires allocation")
        require_text(self.sealed_at, "sealed_at")
        require_text(self.sut_commit, "sut_commit")
        require_text(self.adapter_contract_version, "adapter_contract_version")
        if not isinstance(self.expected_unit_ids, tuple):
            raise MemoryStoreContractError("expected_unit_ids must be a tuple")
        if len(self.expected_unit_ids) != len(set(self.expected_unit_ids)):
            raise MemoryStoreContractError("expected_unit_ids cannot contain duplicates")
        for unit_id in self.expected_unit_ids:
            require_text(unit_id, "expected unit id")
        require_nonnegative_int(self.expected_unit_count, "expected_unit_count")
        if self.expected_unit_count != len(self.expected_unit_ids):
            raise MemoryStoreContractError(
                "expected_unit_count must equal expected_unit_ids length"
            )
        require_sha256(self.content_sha256, "content_sha256")
        require_sha256(self.index_manifest_sha256, "index_manifest_sha256")
        require_nonnegative_int(self.actual_unit_count, "actual_unit_count")
        if not isinstance(self.measurements, MemoryStoreMeasurements):
            raise MemoryStoreContractError("sealed manifest requires measurements")

    @property
    def memory_store_id(self) -> str:
        return self.allocation.memory_store_id

    def status(self) -> MemoryStoreStatus:
        """Derive availability from measured backends; never infer deleted state from a flag."""
        backends = (
            self.measurements.redis,
            self.measurements.elasticsearch,
            self.measurements.milvus,
        )
        if any(item.status != MeasurementStatus.MEASURED for item in backends):
            return MemoryStoreStatus.INCOMPLETE
        if self.actual_unit_count == 0:
            return MemoryStoreStatus.EMPTY
        if any(item.object_count == 0 for item in backends):
            return MemoryStoreStatus.MISSING
        return MemoryStoreStatus.INCLUDED


def backend_identity(value: str) -> str:
    """Alias used by inventory code; preserves the no-secret identity rule."""
    return sanitize_backend_url(value)


def manifest_content_sha256(unit_contents: list[str]) -> str:
    """Return canonical SHA-256 over a list of memory unit content strings."""
    if not isinstance(unit_contents, list) or any(
        not isinstance(item, str) for item in unit_contents
    ):
        raise MemoryStoreContractError("unit contents must be a list of strings")
    return canonical_sha256(list(unit_contents))


def now_utc_iso() -> str:
    """Return current UTC ISO-8601 timestamp with microsecond precision."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def manifest_to_mapping(manifest: MemoryStoreManifest) -> Mapping[str, Any]:
    """Convert a MemoryStoreManifest dataclass recursively into a plain mapping."""
    if not isinstance(manifest, MemoryStoreManifest):
        raise MemoryStoreContractError("manifest must be MemoryStoreManifest")
    return _mapping(manifest)


def _mapping(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _mapping(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _mapping(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mapping(item) for item in value]
    return value


__all__ = [
    "BackendMeasurement",
    "ElasticsearchMemoryLocator",
    "MeasurementStatus",
    "MemoryStoreAllocation",
    "MemoryStoreContractError",
    "MemoryStoreManifest",
    "MemoryStoreMeasurements",
    "MemoryStoreStatus",
    "MilvusMemoryLocator",
    "RedisMemoryLocator",
    "ScopeIdentity",
    "backend_identity",
    "make_memory_store_id",
    "manifest_content_sha256",
    "manifest_to_mapping",
    "now_utc_iso",
    "sanitize_backend_url",
]
