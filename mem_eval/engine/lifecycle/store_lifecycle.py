"""Retained SUT memory-store allocation, sealing, inventory, and lifecycle facade."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.events import Event, EventActor, EventContext
from mem_eval.common.contracts.memory_store import (
    BackendMeasurement,
    ElasticsearchMemoryLocator,
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreManifest,
    MemoryStoreMeasurements,
    MilvusMemoryLocator,
    RedisMemoryLocator,
    ScopeIdentity,
    make_memory_store_id,
    manifest_content_sha256,
    manifest_to_mapping,
    now_utc_iso,
    sanitize_backend_url,
)
from mem_eval.common.contracts.serialization import canonical_json_bytes, canonical_sha256
from mem_eval.common.hashing import sha256_bytes
from mem_eval.engine.lifecycle.store_cleanup import (
    DeleteAuditContext,
    FailedAttemptCleanupRequest,
    MemoryStoreLifecycleError,
    StoreBackendClients,
    cleanup_failed_attempt_stores,
    delete_failed_attempt_store,
    delete_memory_store,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.memory_store_inventory import measure_memory_store
from mem_eval.sut.observer import snapshot_value

_REQUIRED_ENV_VARS = (
    "REDIS_URL",
    "ES_URL",
    "ES_FULLTEXT_INDEX",
    "ES_FULLTEXT_INDEX_L0",
    "ES_FULLTEXT_INDEX_L1",
    "MEM_EVAL_MILVUS_URI",
    "MEM_EVAL_MILVUS_COLLECTION",
    "MEM_EVAL_MILVUS_COLLECTION_L0",
    "MEM_EVAL_MILVUS_COLLECTION_L1",
)


@dataclass(frozen=True)
class MemoryStoreRecord:
    """Materialized lifecycle view of one allocated memory store."""

    allocation: MemoryStoreAllocation
    manifest: MemoryStoreManifest | None
    manifest_artifact_path: str
    active: bool
    deletion_state: str


@dataclass(frozen=True)
class AllocationEnvironmentSpec:
    """Run/sample identity used to capture backend locators from environment variables."""

    run_id: str
    sample_id: int
    sample_attempt: int
    scope: Any
    method_fingerprint: str
    purpose: str = "longmemeval_sample"


@dataclass(frozen=True)
class SealStoreRequest:
    """Provenance, persisted unit inventory, and backend clients for sealing a store."""

    sut_commit: str
    adapter_contract_version: str
    unit_ids: Iterable[str]
    unit_contents: Iterable[str]
    index_manifest: Mapping[str, Any]
    publish_path: str | Path | None = None
    clients: StoreBackendClients = StoreBackendClients()


def allocation_from_mapping(payload: Mapping[str, Any]) -> MemoryStoreAllocation:
    """Reconstruct a ``MemoryStoreAllocation`` from its serialized JSON mapping."""
    return MemoryStoreAllocation(
        schema_version=int(payload["schema_version"]),
        memory_store_id=str(payload["memory_store_id"]),
        run_id=str(payload["run_id"]),
        sample_id=int(payload["sample_id"]),
        sample_attempt=int(payload["sample_attempt"]),
        purpose=str(payload["purpose"]),
        method_fingerprint=str(payload["method_fingerprint"]),
        created_at=str(payload["created_at"]),
        scope=ScopeIdentity(**payload["scope"]),
        redis=RedisMemoryLocator(**payload["redis"]),
        elasticsearch=ElasticsearchMemoryLocator(
            endpoint_identity=payload["elasticsearch"]["endpoint_identity"],
            indexes=tuple(payload["elasticsearch"]["indexes"]),
        ),
        milvus=MilvusMemoryLocator(
            uri_identity=payload["milvus"]["uri_identity"],
            collections=tuple(payload["milvus"]["collections"]),
        ),
    )


def manifest_from_mapping(payload: Mapping[str, Any]) -> MemoryStoreManifest:
    """Reconstruct a ``MemoryStoreManifest`` from its serialized JSON mapping."""
    allocation = allocation_from_mapping(payload["allocation"])
    raw_measurements = payload["measurements"]

    def _measurement(name: str) -> BackendMeasurement:
        item = raw_measurements[name]
        return BackendMeasurement(
            status=MeasurementStatus(item["status"]),
            object_count=item.get("object_count"),
            storage_bytes=item.get("storage_bytes"),
            source=item["source"],
            observed_at=item["observed_at"],
            error=item.get("error", ""),
        )

    return MemoryStoreManifest(
        schema_version=int(payload["schema_version"]),
        allocation=allocation,
        sealed_at=str(payload["sealed_at"]),
        sut_commit=str(payload["sut_commit"]),
        adapter_contract_version=str(payload["adapter_contract_version"]),
        expected_unit_ids=tuple(payload["expected_unit_ids"]),
        expected_unit_count=int(payload["expected_unit_count"]),
        content_sha256=str(payload["content_sha256"]),
        index_manifest_sha256=str(payload["index_manifest_sha256"]),
        actual_unit_count=int(payload["actual_unit_count"]),
        measurements=MemoryStoreMeasurements(
            redis=_measurement("redis"),
            elasticsearch=_measurement("elasticsearch"),
            milvus=_measurement("milvus"),
        ),
    )


def allocation_from_environment(spec: AllocationEnvironmentSpec) -> MemoryStoreAllocation:
    """Build a ``MemoryStoreAllocation`` from the active process environment."""
    missing = [name for name in _REQUIRED_ENV_VARS if not os.environ.get(name)]
    if missing:
        raise MemoryStoreLifecycleError(f"memory store environment is incomplete: {missing}")
    scope_identity = ScopeIdentity(
        org=getattr(spec.scope, "org", ""),
        space=getattr(spec.scope, "space", ""),
        user=getattr(spec.scope, "user", ""),
        agent=getattr(spec.scope, "agent", ""),
        session=getattr(spec.scope, "session", ""),
    )
    redis_url = os.environ["REDIS_URL"]
    parsed = urlsplit(redis_url)
    database = int((parsed.path or "/0").lstrip("/"))
    store_id = make_memory_store_id(spec.run_id, spec.sample_id, spec.sample_attempt, spec.purpose)
    return MemoryStoreAllocation(
        schema_version=1,
        memory_store_id=store_id,
        run_id=spec.run_id,
        sample_id=spec.sample_id,
        sample_attempt=spec.sample_attempt,
        purpose=spec.purpose,
        method_fingerprint=spec.method_fingerprint,
        created_at=now_utc_iso(),
        scope=scope_identity,
        redis=RedisMemoryLocator(
            url_identity=sanitize_backend_url(redis_url),
            database=database,
            scope_prefix=scope_identity.redis_prefix,
        ),
        elasticsearch=ElasticsearchMemoryLocator(
            endpoint_identity=sanitize_backend_url(os.environ["ES_URL"]),
            indexes=(
                os.environ["ES_FULLTEXT_INDEX_L0"],
                os.environ["ES_FULLTEXT_INDEX_L1"],
                os.environ["ES_FULLTEXT_INDEX"],
            ),
        ),
        milvus=MilvusMemoryLocator(
            uri_identity=sanitize_backend_url(os.environ["MEM_EVAL_MILVUS_URI"]),
            collections=(
                os.environ["MEM_EVAL_MILVUS_COLLECTION_L0"],
                os.environ["MEM_EVAL_MILVUS_COLLECTION_L1"],
                os.environ["MEM_EVAL_MILVUS_COLLECTION"],
            ),
        ),
    )


def apply_allocation_to_environment(allocation: MemoryStoreAllocation) -> None:
    """Write backend locator endpoints and index/collection names into ``os.environ``."""
    os.environ["REDIS_URL"] = allocation.redis.connection_url
    os.environ["ES_URL"] = allocation.elasticsearch.endpoint_identity
    (
        os.environ["ES_FULLTEXT_INDEX_L0"],
        os.environ["ES_FULLTEXT_INDEX_L1"],
        os.environ["ES_FULLTEXT_INDEX"],
    ) = allocation.elasticsearch.indexes
    os.environ["MEM_EVAL_MILVUS_URI"] = allocation.milvus.uri_identity
    (
        os.environ["MEM_EVAL_MILVUS_COLLECTION_L0"],
        os.environ["MEM_EVAL_MILVUS_COLLECTION_L1"],
        os.environ["MEM_EVAL_MILVUS_COLLECTION"],
    ) = allocation.milvus.collections


class MemoryStoreLifecycle:
    """Manage memory store allocations, sealing manifests, inventory, and deletion."""

    def __init__(self, run_store: RunStore, artifact_store: ArtifactStore) -> None:
        self.run_store = run_store
        self.artifact_store = artifact_store

    def ensure_allocation(self, allocation: MemoryStoreAllocation) -> MemoryStoreAllocation:
        """Record an allocation idempotently and mark its owner reference active."""
        if not isinstance(allocation, MemoryStoreAllocation):
            raise TypeError("allocation must be MemoryStoreAllocation")
        existing = self.get_allocation(allocation.run_id, allocation.memory_store_id)
        if existing is not None:
            if replace(existing, created_at=allocation.created_at) != allocation:
                raise MemoryStoreLifecycleError(
                    "existing memory store allocation differs from requested locators"
                )
            return existing
        event = Event(
            schema_version=1,
            event_id=canonical_sha256(
                {"event": "memory_store.allocated", "store": asdict(allocation)}
            ),
            event_type="memory_store.allocated",
            actor=EventActor.CONTROL,
            occurred_at=now_utc_iso(),
            context=EventContext(
                run_id=allocation.run_id,
                sample_id=allocation.sample_id,
                sample_attempt=allocation.sample_attempt,
            ),
            payload={"allocation": asdict(allocation)},
        )
        self.run_store.append_event(event)
        self.run_store.add_memory_store_reference(
            allocation.memory_store_id,
            allocation.run_id,
            allocation.purpose,
            active=True,
        )
        return allocation

    def get_allocation(self, run_id: str, memory_store_id: str) -> MemoryStoreAllocation | None:
        """Look up one recorded allocation for a run."""
        for event in self.run_store.list_events(run_id, "memory_store.allocated"):
            payload = event.payload.get("allocation")
            if isinstance(payload, Mapping) and payload.get("memory_store_id") == memory_store_id:
                return allocation_from_mapping(payload)
        return None

    def list_allocations(self, run_id: str) -> tuple[MemoryStoreAllocation, ...]:
        """List all unique memory store allocations recorded for a run."""
        allocations: dict[str, MemoryStoreAllocation] = {}
        for event in self.run_store.list_events(run_id, "memory_store.allocated"):
            payload = event.payload.get("allocation")
            if isinstance(payload, Mapping):
                allocation = allocation_from_mapping(payload)
                allocations[allocation.memory_store_id] = allocation
        return tuple(allocations.values())

    def _load_sealed_manifest(self, artifact_path: str, digest: str) -> MemoryStoreManifest:
        target = self.artifact_store.root / artifact_path
        raw = target.read_bytes()
        if sha256_bytes(raw) != digest:
            raise MemoryStoreLifecycleError(f"sealed manifest hash mismatch: {artifact_path}")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, Mapping):
            raise MemoryStoreLifecycleError(f"sealed manifest is not an object: {artifact_path}")
        return manifest_from_mapping(payload)

    def list_records(self, run_id: str) -> tuple[MemoryStoreRecord, ...]:
        """Return allocations joined with sealed manifests, active refs, and deletion state."""
        sealed: dict[str, tuple[str, str]] = {}
        for event in self.run_store.list_events(run_id, "memory_store.sealed"):
            store_id = str(event.payload.get("memory_store_id", ""))
            artifact_path = str(event.payload.get("artifact_path", ""))
            digest = str(event.payload.get("manifest_sha256", ""))
            if store_id and artifact_path and digest:
                sealed[store_id] = (artifact_path, digest)

        deletion: dict[str, str] = {}
        for event in self.run_store.list_events(run_id):
            if event.event_type in {"memory_store.deleted", "memory_store.delete_failed"}:
                store_id = str(event.payload.get("memory_store_id", ""))
                if store_id:
                    deletion[store_id] = event.event_type.rsplit(".", 1)[-1]

        records: list[MemoryStoreRecord] = []
        for allocation in self.list_allocations(run_id):
            artifact_path, digest = sealed.get(allocation.memory_store_id, ("", ""))
            manifest = self._load_sealed_manifest(artifact_path, digest) if artifact_path else None
            active_refs = self.run_store.active_memory_store_references(allocation.memory_store_id)
            records.append(
                MemoryStoreRecord(
                    allocation=allocation,
                    manifest=manifest,
                    manifest_artifact_path=artifact_path,
                    active=bool(active_refs),
                    deletion_state=deletion.get(allocation.memory_store_id, ""),
                )
            )
        return tuple(records)

    def seal(
        self,
        allocation: MemoryStoreAllocation,
        request: SealStoreRequest,
    ) -> MemoryStoreManifest:
        """Measure backends, write immutable manifest artifact, and append sealed event."""
        normalized_ids = tuple(request.unit_ids)
        normalized_contents = list(request.unit_contents)
        if len(normalized_ids) != len(normalized_contents):
            raise MemoryStoreLifecycleError("unit_ids and unit_contents must have equal lengths")
        measurements = measure_memory_store(
            allocation,
            redis_client=request.clients.redis_client,
            elasticsearch_client=request.clients.elasticsearch_client,
            milvus_client=request.clients.milvus_client,
        )
        manifest = MemoryStoreManifest(
            schema_version=1,
            allocation=allocation,
            sealed_at=now_utc_iso(),
            sut_commit=request.sut_commit,
            adapter_contract_version=request.adapter_contract_version,
            expected_unit_ids=normalized_ids,
            expected_unit_count=len(normalized_ids),
            content_sha256=manifest_content_sha256(normalized_contents),
            index_manifest_sha256=canonical_sha256(request.index_manifest),
            actual_unit_count=measurements.redis.object_count or 0,
            measurements=measurements,
        )
        mapping = manifest_to_mapping(manifest)
        manifest_bytes = canonical_json_bytes(mapping) + b"\n"
        digest = sha256_bytes(manifest_bytes)
        artifact_path = f"memory-stores/{allocation.memory_store_id}/{digest}.json"
        target = self.artifact_store.root / artifact_path
        if target.exists():
            if target.read_bytes() != manifest_bytes:
                raise MemoryStoreLifecycleError(
                    "sealed manifest artifact exists with different content"
                )
        else:
            self.artifact_store.put_json(artifact_path, mapping)
        if request.publish_path is not None:
            atomic_write_json(request.publish_path, snapshot_value(mapping))
        self.run_store.append_event(
            Event(
                schema_version=1,
                event_id=str(uuid.uuid4()),
                event_type="memory_store.sealed",
                actor=EventActor.CONTROL,
                occurred_at=now_utc_iso(),
                context=EventContext(
                    run_id=allocation.run_id,
                    sample_id=allocation.sample_id,
                    sample_attempt=allocation.sample_attempt,
                ),
                payload={
                    "memory_store_id": allocation.memory_store_id,
                    "manifest_sha256": digest,
                    "artifact_path": artifact_path,
                },
            )
        )
        return manifest

    def delete(
        self,
        allocation: MemoryStoreAllocation,
        clients: StoreBackendClients,
        *,
        consumer_stores: Iterable[RunStore] = (),
    ) -> Mapping[str, Any]:
        """Manually delete a retained store after active-consumer verification."""
        return delete_memory_store(
            self.run_store, allocation, clients, consumer_stores=consumer_stores
        )

    def cleanup_failed_attempt(
        self,
        request: FailedAttemptCleanupRequest,
        backend_factory: Callable[[MemoryStoreAllocation], Any],
    ) -> tuple[Mapping[str, Any], ...]:
        """Delete all allocations created by one failed or blocked sample attempt."""
        target = (request.sample_id, request.sample_attempt)
        allocations = tuple(
            allocation
            for allocation in self.list_allocations(request.run_id)
            if (allocation.sample_id, allocation.sample_attempt) == target
        )
        return cleanup_failed_attempt_stores(self.run_store, allocations, request, backend_factory)

    def delete_failed_attempt(
        self,
        allocation: MemoryStoreAllocation,
        clients: StoreBackendClients,
        audit: DeleteAuditContext,
        *,
        consumer_stores: Iterable[RunStore] = (),
    ) -> Mapping[str, Any]:
        """Delete a single failed/blocked attempt store after checking other consumers."""
        return delete_failed_attempt_store(
            self.run_store,
            allocation,
            clients,
            audit,
            consumer_stores=consumer_stores,
        )


__all__ = [
    "AllocationEnvironmentSpec",
    "MemoryStoreLifecycle",
    "MemoryStoreLifecycleError",
    "MemoryStoreRecord",
    "SealStoreRequest",
    "allocation_from_environment",
    "allocation_from_mapping",
    "apply_allocation_to_environment",
    "manifest_from_mapping",
]
