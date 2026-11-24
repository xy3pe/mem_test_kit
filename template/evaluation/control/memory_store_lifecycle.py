"""Retained SUT memory-store allocation, sealing, inventory, and audited deletion."""

from __future__ import annotations

import json
import hashlib
import os
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from time import perf_counter
from urllib.parse import urlsplit

from ..contracts.events import Event, EventActor, EventContext
from ..contracts.memory_store import (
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
from ..contracts.specs import canonical_json_bytes, canonical_sha256
from ..storage.artifact_store import ArtifactStore
from ..storage.run_store import RunStore
from ..sut.memory_store_inventory import measure_memory_store
from ..sut.observer import snapshot_value


@dataclass(frozen=True)
class MemoryStoreRecord:
    allocation: MemoryStoreAllocation
    manifest: MemoryStoreManifest | None
    manifest_artifact_path: str
    active: bool
    deletion_state: str


class MemoryStoreLifecycleError(RuntimeError):
    """A memory store cannot be allocated, sealed, or deleted safely."""


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _allocation_from_mapping(payload: Mapping[str, Any]) -> MemoryStoreAllocation:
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


def allocation_from_environment(
    *,
    run_id: str,
    sample_id: int,
    sample_attempt: int,
    scope: Any,
    method_fingerprint: str,
    purpose: str = "longmemeval_sample",
) -> MemoryStoreAllocation:
    required = (
        "REDIS_URL",
        "ES_URL",
        "ES_FULLTEXT_INDEX",
        "ES_FULLTEXT_INDEX_L0",
        "ES_FULLTEXT_INDEX_L1",
        "MEM2_MILVUS_URI",
        "MEM2_MILVUS_COLLECTION",
        "MEM2_MILVUS_COLLECTION_L0",
        "MEM2_MILVUS_COLLECTION_L1",
    )
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise MemoryStoreLifecycleError(
            f"memory store environment is incomplete: {missing}"
        )
    scope_identity = ScopeIdentity(
        org=getattr(scope, "org", ""),
        space=getattr(scope, "space", ""),
        user=getattr(scope, "user", ""),
        agent=getattr(scope, "agent", ""),
        session=getattr(scope, "session", ""),
    )
    redis_url = os.environ["REDIS_URL"]
    parsed = urlsplit(redis_url)
    database = int((parsed.path or "/0").lstrip("/"))
    store_id = make_memory_store_id(run_id, sample_id, sample_attempt, purpose)
    return MemoryStoreAllocation(
        schema_version=1,
        memory_store_id=store_id,
        run_id=run_id,
        sample_id=sample_id,
        sample_attempt=sample_attempt,
        purpose=purpose,
        method_fingerprint=method_fingerprint,
        created_at=_iso_now(),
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
            uri_identity=sanitize_backend_url(os.environ["MEM2_MILVUS_URI"]),
            collections=(
                os.environ["MEM2_MILVUS_COLLECTION_L0"],
                os.environ["MEM2_MILVUS_COLLECTION_L1"],
                os.environ["MEM2_MILVUS_COLLECTION"],
            ),
        ),
    )


def apply_allocation_to_environment(allocation: MemoryStoreAllocation) -> None:
    os.environ["REDIS_URL"] = allocation.redis.connection_url
    os.environ["ES_URL"] = allocation.elasticsearch.endpoint_identity
    (
        os.environ["ES_FULLTEXT_INDEX_L0"],
        os.environ["ES_FULLTEXT_INDEX_L1"],
        os.environ["ES_FULLTEXT_INDEX"],
    ) = allocation.elasticsearch.indexes
    os.environ["MEM2_MILVUS_URI"] = allocation.milvus.uri_identity
    (
        os.environ["MEM2_MILVUS_COLLECTION_L0"],
        os.environ["MEM2_MILVUS_COLLECTION_L1"],
        os.environ["MEM2_MILVUS_COLLECTION"],
    ) = allocation.milvus.collections


def _write_atomic_json(path: str | Path, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(snapshot_value(payload), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


class MemoryStoreLifecycle:
    def __init__(self, run_store: RunStore, artifact_store: ArtifactStore) -> None:
        self.run_store = run_store
        self.artifact_store = artifact_store

    def ensure_allocation(
        self, allocation: MemoryStoreAllocation
    ) -> MemoryStoreAllocation:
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
            occurred_at=_iso_now(),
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

    def get_allocation(
        self, run_id: str, memory_store_id: str
    ) -> MemoryStoreAllocation | None:
        for event in self.run_store.list_events(run_id, "memory_store.allocated"):
            payload = event.payload.get("allocation")
            if isinstance(payload, Mapping) and payload.get("memory_store_id") == memory_store_id:
                return _allocation_from_mapping(payload)
        return None

    def list_allocations(self, run_id: str) -> tuple[MemoryStoreAllocation, ...]:
        allocations: dict[str, MemoryStoreAllocation] = {}
        for event in self.run_store.list_events(run_id, "memory_store.allocated"):
            payload = event.payload.get("allocation")
            if isinstance(payload, Mapping):
                allocation = _allocation_from_mapping(payload)
                allocations[allocation.memory_store_id] = allocation
        return tuple(allocations.values())

    def list_records(self, run_id: str) -> tuple[MemoryStoreRecord, ...]:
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
        records = []
        for allocation in self.list_allocations(run_id):
            artifact_path, digest = sealed.get(
                allocation.memory_store_id, ("", "")
            )
            manifest = None
            if artifact_path:
                target = self.artifact_store.root / artifact_path
                raw = target.read_bytes()
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise MemoryStoreLifecycleError(
                        f"sealed manifest hash mismatch: {artifact_path}"
                    )
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, Mapping):
                    raise MemoryStoreLifecycleError(
                        f"sealed manifest is not an object: {artifact_path}"
                    )
                manifest = manifest_from_mapping(payload)
            records.append(
                MemoryStoreRecord(
                    allocation=allocation,
                    manifest=manifest,
                    manifest_artifact_path=artifact_path,
                    active=bool(
                        self.run_store.active_memory_store_references(
                            allocation.memory_store_id
                        )
                    ),
                    deletion_state=deletion.get(
                        allocation.memory_store_id, ""
                    ),
                )
            )
        return tuple(records)
    def seal(
        self,
        allocation: MemoryStoreAllocation,
        *,
        sut_commit: str,
        adapter_contract_version: str,
        unit_ids: Iterable[str],
        unit_contents: Iterable[str],
        index_manifest: Mapping[str, Any],
        publish_path: str | Path | None = None,
        redis_client: Any = None,
        elasticsearch_client: Any = None,
        milvus_client: Any = None,
    ) -> MemoryStoreManifest:
        normalized_ids = tuple(unit_ids)
        normalized_contents = list(unit_contents)
        if len(normalized_ids) != len(normalized_contents):
            raise MemoryStoreLifecycleError(
                "unit_ids and unit_contents must have equal lengths"
            )
        measurements = measure_memory_store(
            allocation,
            redis_client=redis_client,
            elasticsearch_client=elasticsearch_client,
            milvus_client=milvus_client,
        )
        manifest = MemoryStoreManifest(
            schema_version=1,
            allocation=allocation,
            sealed_at=_iso_now(),
            sut_commit=sut_commit,
            adapter_contract_version=adapter_contract_version,
            expected_unit_ids=normalized_ids,
            expected_unit_count=len(normalized_ids),
            content_sha256=manifest_content_sha256(normalized_contents),
            index_manifest_sha256=canonical_sha256(index_manifest),
            actual_unit_count=measurements.redis.object_count or 0,
            measurements=measurements,
        )
        mapping = manifest_to_mapping(manifest)
        manifest_bytes = canonical_json_bytes(mapping) + b"\n"
        digest = hashlib.sha256(manifest_bytes).hexdigest()
        artifact_path = f"memory-stores/{allocation.memory_store_id}/{digest}.json"
        target = self.artifact_store.root / artifact_path
        if target.exists():
            if target.read_bytes() != manifest_bytes:
                raise MemoryStoreLifecycleError(
                    "sealed manifest artifact exists with different content"
                )
        else:
            self.artifact_store.put_json(artifact_path, mapping)
        if publish_path is not None:
            _write_atomic_json(publish_path, mapping)
        self.run_store.append_event(
            Event(
                schema_version=1,
                event_id=str(uuid.uuid4()),
                event_type="memory_store.sealed",
                actor=EventActor.CONTROL,
                occurred_at=_iso_now(),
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
        *,
        redis_client: Any,
        elasticsearch_client: Any,
        milvus_client: Any,
        consumer_stores: Iterable[RunStore] = (),
    ) -> Mapping[str, Any]:
        stores = {id(self.run_store): self.run_store}
        stores.update({id(store): store for store in consumer_stores})
        active = tuple(
            (store.database_path, run_id, purpose)
            for store in stores.values()
            for run_id, purpose in store.active_memory_store_references(
                allocation.memory_store_id
            )
        )
        lease_resource = f"memory_store:{allocation.memory_store_id}"
        active_leases = tuple(
            str(store.database_path)
            for store in stores.values()
            if store.has_active_lease(lease_resource)
        )
        owner_run = self.run_store.get_run(allocation.run_id)
        owner_active = owner_run is not None and owner_run.status in {
            "pending",
            "running",
            "paused",
        }
        if active or active_leases or owner_active:
            raise MemoryStoreLifecycleError(
                "memory store is active: "
                f"refs={active} owner_active={owner_active} "
                f"leases={active_leases} lease={lease_resource}"
            )
        return self._delete_audited(
            allocation,
            redis_client=redis_client,
            elasticsearch_client=elasticsearch_client,
            milvus_client=milvus_client,
            outcome_status="manual",
            failure_class="",
            reason="manual",
        )

    def cleanup_failed_attempt(
        self,
        *,
        run_id: str,
        sample_id: int,
        sample_attempt: int,
        outcome_status: str,
        failure_class: str,
        backend_factory: Callable[[MemoryStoreAllocation], Any],
    ) -> tuple[Mapping[str, Any], ...]:
        if outcome_status not in {"failed", "blocked"}:
            raise ValueError(
                "failed-attempt cleanup requires failed or blocked outcome"
            )
        reason = (
            "attempt_blocked" if outcome_status == "blocked" else "attempt_failed"
        )
        allocations = tuple(
            allocation
            for allocation in self.list_allocations(run_id)
            if allocation.sample_id == sample_id
            and allocation.sample_attempt == sample_attempt
        )
        results: list[Mapping[str, Any]] = []
        for allocation in allocations:
            try:
                with backend_factory(allocation) as backends:
                    result = self.delete_failed_attempt(
                        allocation,
                        redis_client=backends.redis_client,
                        elasticsearch_client=backends.elasticsearch_client,
                        milvus_client=backends.milvus_client,
                        outcome_status=outcome_status,
                        failure_class=failure_class,
                    )
            except Exception as exc:
                self._record_delete_error(
                    allocation,
                    reason=reason,
                    outcome_status=outcome_status,
                    failure_class=failure_class,
                    error=exc,
                )
                result = {
                    "memory_store_id": allocation.memory_store_id,
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "error": str(exc)[:1000],
                }
            results.append(result)
        return tuple(results)

    def delete_failed_attempt(
        self,
        allocation: MemoryStoreAllocation,
        *,
        redis_client: Any,
        elasticsearch_client: Any,
        milvus_client: Any,
        outcome_status: str,
        failure_class: str,
        consumer_stores: Iterable[RunStore] = (),
    ) -> Mapping[str, Any]:
        if outcome_status not in {"failed", "blocked"}:
            raise MemoryStoreLifecycleError(
                "failed-attempt delete requires failed or blocked outcome"
            )
        stores = {id(self.run_store): self.run_store}
        stores.update({id(store): store for store in consumer_stores})
        active = tuple(
            (store.database_path, run_id, purpose)
            for store in stores.values()
            for run_id, purpose in store.active_memory_store_references(
                allocation.memory_store_id
            )
        )
        expected_reference = (allocation.run_id, allocation.purpose)
        unexpected = tuple(
            item for item in active if item[1:] != expected_reference
        )
        lease_resource = f"memory_store:{allocation.memory_store_id}"
        active_leases = tuple(
            str(store.database_path)
            for store in stores.values()
            if store.has_active_lease(lease_resource)
        )
        if unexpected or active_leases:
            raise MemoryStoreLifecycleError(
                "failed attempt memory store has other active consumers: "
                f"refs={unexpected} leases={active_leases} lease={lease_resource}"
            )
        self.run_store.add_memory_store_reference(
            allocation.memory_store_id,
            allocation.run_id,
            allocation.purpose,
            active=False,
        )
        return self._delete_audited(
            allocation,
            redis_client=redis_client,
            elasticsearch_client=elasticsearch_client,
            milvus_client=milvus_client,
            outcome_status=outcome_status,
            failure_class=failure_class,
            reason=(
                "attempt_blocked"
                if outcome_status == "blocked"
                else "attempt_failed"
            ),
        )

    def _record_delete_error(
        self,
        allocation: MemoryStoreAllocation,
        *,
        reason: str,
        outcome_status: str,
        failure_class: str,
        error: BaseException,
    ) -> None:
        self.run_store.append_event(
            Event(
                schema_version=1,
                event_id=str(uuid.uuid4()),
                event_type="memory_store.delete_failed",
                actor=EventActor.CONTROL,
                occurred_at=_iso_now(),
                context=EventContext(
                    run_id=allocation.run_id,
                    sample_id=allocation.sample_id,
                    sample_attempt=allocation.sample_attempt,
                ),
                payload={
                    "memory_store_id": allocation.memory_store_id,
                    "ok": False,
                    "reason": reason,
                    "outcome_status": outcome_status,
                    "failure_class": failure_class,
                    "error_type": type(error).__name__,
                    "error": str(error)[:1000],
                },
            )
        )

    def _delete_audited(
        self,
        allocation: MemoryStoreAllocation,
        *,
        redis_client: Any,
        elasticsearch_client: Any,
        milvus_client: Any,
        outcome_status: str,
        failure_class: str,
        reason: str,
    ) -> Mapping[str, Any]:
        measurements = measure_memory_store(
            allocation,
            redis_client=redis_client,
            elasticsearch_client=elasticsearch_client,
            milvus_client=milvus_client,
        )
        audit_id = str(uuid.uuid4())
        base_context = EventContext(
            run_id=allocation.run_id,
            sample_id=allocation.sample_id,
            sample_attempt=allocation.sample_attempt,
            correlation_id=audit_id,
        )
        self.run_store.append_event(
            Event(
                schema_version=1,
                event_id=str(uuid.uuid4()),
                event_type="memory_store.delete_intent",
                actor=EventActor.CONTROL,
                occurred_at=_iso_now(),
                context=base_context,
                payload={
                    "audit_id": audit_id,
                    "measurements": measurements,
                    "memory_store_id": allocation.memory_store_id,
                    "reason": reason,
                    "outcome_status": outcome_status,
                    "failure_class": failure_class,
                },
            )
        )
        results: dict[str, Any] = {}
        redis_started = perf_counter()
        try:
            keys = list(
                redis_client.scan_iter(
                    match=f"{allocation.redis.scope_prefix}*",
                    count=1000,
                )
            )
            deleted = 0
            for start in range(0, len(keys), 500):
                deleted += int(redis_client.delete(*keys[start : start + 500]))
            results["redis"] = {
                "ok": True,
                "deleted": deleted,
                "duration_seconds": perf_counter() - redis_started,
            }
        except Exception as exc:
            results["redis"] = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "duration_seconds": perf_counter() - redis_started,
            }
        try:
            elasticsearch_started = perf_counter()
            elasticsearch_client.indices.delete(
                index=list(allocation.elasticsearch.indexes),
                ignore=[404],
            )
            results["elasticsearch"] = {
                "ok": True,
                "duration_seconds": perf_counter() - elasticsearch_started,
            }
        except Exception as exc:
            results["elasticsearch"] = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        try:
            milvus_started = perf_counter()
            dropped = []
            for collection in allocation.milvus.collections:
                if milvus_client.has_collection(collection):
                    milvus_client.drop_collection(collection)
                    dropped.append(collection)
            results["milvus"] = {
                "ok": True,
                "dropped": dropped,
                "duration_seconds": perf_counter() - milvus_started,
            }
        except Exception as exc:
            results["milvus"] = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        results["redis"]["duration_seconds"] = perf_counter() - redis_started
        results["elasticsearch"]["duration_seconds"] = (
            perf_counter() - elasticsearch_started
        )
        results["milvus"]["duration_seconds"] = perf_counter() - milvus_started
        ok = all(item["ok"] for item in results.values())
        self.run_store.append_event(
            Event(
                schema_version=1,
                event_id=str(uuid.uuid4()),
                event_type=(
                    "memory_store.deleted"
                    if ok
                    else "memory_store.delete_failed"
                ),
                actor=EventActor.CONTROL,
                occurred_at=_iso_now(),
                context=base_context,
                payload={
                    "audit_id": audit_id,
                    "memory_store_id": allocation.memory_store_id,
                    "backends": results,
                    "ok": ok,
                    "reason": reason,
                    "outcome_status": outcome_status,
                    "failure_class": failure_class,
                },
            )
        )
        return {"memory_store_id": allocation.memory_store_id, "ok": ok, "backends": results}


def manifest_from_mapping(payload: Mapping[str, Any]) -> MemoryStoreManifest:
    allocation = _allocation_from_mapping(payload["allocation"])
    raw_measurements = payload["measurements"]

    def measurement(name: str) -> BackendMeasurement:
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
            redis=measurement("redis"),
            elasticsearch=measurement("elasticsearch"),
            milvus=measurement("milvus"),
        ),
    )
