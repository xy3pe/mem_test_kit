"""Audited deletion and failed-attempt cleanup for retained SUT memory stores."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from mem_eval.common.contracts.events import Event, EventActor, EventContext
from mem_eval.common.contracts.memory_store import MemoryStoreAllocation, now_utc_iso
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.memory_store_inventory import measure_memory_store

_ACTIVE_OWNER_STATUSES = frozenset({"pending", "running", "paused"})


class MemoryStoreLifecycleError(RuntimeError):
    """A memory store cannot be allocated, sealed, or deleted safely."""


@dataclass(frozen=True)
class StoreBackendClients:
    """Bundle of backend storage clients for one memory store."""

    redis_client: Any = None
    elasticsearch_client: Any = None
    milvus_client: Any = None


@dataclass(frozen=True)
class DeleteAuditContext:
    """Audit metadata attached to memory store deletion intent and outcome events."""

    outcome_status: str
    failure_class: str = ""
    reason: str = "manual"


@dataclass(frozen=True)
class FailedAttemptCleanupRequest:
    """Target failed or blocked sample attempt for automatic store cleanup."""

    run_id: str
    sample_id: int
    sample_attempt: int
    outcome_status: str
    failure_class: str


def _collect_stores(
    run_store: RunStore,
    consumer_stores: Iterable[RunStore],
) -> dict[int, RunStore]:
    stores = {id(run_store): run_store}
    stores.update({id(store): store for store in consumer_stores})
    return stores


def _active_refs_and_leases(
    stores: Mapping[int, RunStore],
    memory_store_id: str,
) -> tuple[tuple[tuple[Any, str, str], ...], tuple[str, ...], str]:
    active_refs = tuple(
        (store.database_path, run_id, purpose)
        for store in stores.values()
        for run_id, purpose in store.active_memory_store_references(memory_store_id)
    )
    lease_resource = f"memory_store:{memory_store_id}"
    active_leases = tuple(
        str(store.database_path)
        for store in stores.values()
        if store.has_active_lease(lease_resource)
    )
    return active_refs, active_leases, lease_resource


def _delete_redis(redis_client: Any, allocation: MemoryStoreAllocation) -> dict[str, Any]:
    started = perf_counter()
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
        return {
            "ok": True,
            "deleted": deleted,
            "duration_seconds": perf_counter() - started,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{exc.__class__.__name__}: {exc}",
            "duration_seconds": perf_counter() - started,
        }


def _delete_elasticsearch(
    elasticsearch_client: Any,
    allocation: MemoryStoreAllocation,
) -> dict[str, Any]:
    started = perf_counter()
    try:
        elasticsearch_client.indices.delete(
            index=list(allocation.elasticsearch.indexes),
            ignore=[404],
        )
        return {
            "ok": True,
            "duration_seconds": perf_counter() - started,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{exc.__class__.__name__}: {exc}",
            "duration_seconds": perf_counter() - started,
        }


def _delete_milvus(milvus_client: Any, allocation: MemoryStoreAllocation) -> dict[str, Any]:
    started = perf_counter()
    try:
        dropped: list[str] = []
        for collection in allocation.milvus.collections:
            if milvus_client.has_collection(collection):
                milvus_client.drop_collection(collection)
                dropped.append(collection)
        return {
            "ok": True,
            "dropped": dropped,
            "duration_seconds": perf_counter() - started,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{exc.__class__.__name__}: {exc}",
            "duration_seconds": perf_counter() - started,
        }


def delete_store_backends(
    allocation: MemoryStoreAllocation,
    clients: StoreBackendClients,
) -> dict[str, Any]:
    """Delete Redis keys, Elasticsearch indexes, and Milvus collections for one store."""
    return {
        "redis": _delete_redis(clients.redis_client, allocation),
        "elasticsearch": _delete_elasticsearch(clients.elasticsearch_client, allocation),
        "milvus": _delete_milvus(clients.milvus_client, allocation),
    }


def record_delete_error(
    run_store: RunStore,
    allocation: MemoryStoreAllocation,
    audit: DeleteAuditContext,
    error: BaseException,
) -> None:
    """Append an audited ``memory_store.delete_failed`` event."""
    run_store.append_event(
        Event(
            schema_version=1,
            event_id=str(uuid.uuid4()),
            event_type="memory_store.delete_failed",
            actor=EventActor.CONTROL,
            occurred_at=now_utc_iso(),
            context=EventContext(
                run_id=allocation.run_id,
                sample_id=allocation.sample_id,
                sample_attempt=allocation.sample_attempt,
            ),
            payload={
                "memory_store_id": allocation.memory_store_id,
                "ok": False,
                "reason": audit.reason,
                "outcome_status": audit.outcome_status,
                "failure_class": audit.failure_class,
                "error_type": error.__class__.__name__,
                "error": str(error)[:1000],
            },
        )
    )


def delete_audited(
    run_store: RunStore,
    allocation: MemoryStoreAllocation,
    clients: StoreBackendClients,
    audit: DeleteAuditContext,
) -> Mapping[str, Any]:
    """Measure store, log delete intent, purge backends, and log deletion result."""
    measurements = measure_memory_store(
        allocation,
        redis_client=clients.redis_client,
        elasticsearch_client=clients.elasticsearch_client,
        milvus_client=clients.milvus_client,
    )
    audit_id = str(uuid.uuid4())
    base_context = EventContext(
        run_id=allocation.run_id,
        sample_id=allocation.sample_id,
        sample_attempt=allocation.sample_attempt,
        correlation_id=audit_id,
    )
    run_store.append_event(
        Event(
            schema_version=1,
            event_id=str(uuid.uuid4()),
            event_type="memory_store.delete_intent",
            actor=EventActor.CONTROL,
            occurred_at=now_utc_iso(),
            context=base_context,
            payload={
                "audit_id": audit_id,
                "measurements": measurements,
                "memory_store_id": allocation.memory_store_id,
                "reason": audit.reason,
                "outcome_status": audit.outcome_status,
                "failure_class": audit.failure_class,
            },
        )
    )
    results = delete_store_backends(allocation, clients)
    ok = all(item["ok"] for item in results.values())
    run_store.append_event(
        Event(
            schema_version=1,
            event_id=str(uuid.uuid4()),
            event_type="memory_store.deleted" if ok else "memory_store.delete_failed",
            actor=EventActor.CONTROL,
            occurred_at=now_utc_iso(),
            context=base_context,
            payload={
                "audit_id": audit_id,
                "memory_store_id": allocation.memory_store_id,
                "backends": results,
                "ok": ok,
                "reason": audit.reason,
                "outcome_status": audit.outcome_status,
                "failure_class": audit.failure_class,
            },
        )
    )
    return {"memory_store_id": allocation.memory_store_id, "ok": ok, "backends": results}


def delete_memory_store(
    run_store: RunStore,
    allocation: MemoryStoreAllocation,
    clients: StoreBackendClients,
    consumer_stores: Iterable[RunStore] = (),
) -> Mapping[str, Any]:
    """Delete a memory store manually after verifying no active consumers or owner run."""
    stores = _collect_stores(run_store, consumer_stores)
    active, active_leases, lease_resource = _active_refs_and_leases(
        stores, allocation.memory_store_id
    )
    owner_run = run_store.get_run(allocation.run_id)
    owner_active = owner_run is not None and owner_run.status in _ACTIVE_OWNER_STATUSES
    if active or active_leases or owner_active:
        raise MemoryStoreLifecycleError(
            "memory store is active: "
            f"refs={active} owner_active={owner_active} "
            f"leases={active_leases} lease={lease_resource}"
        )
    return delete_audited(
        run_store,
        allocation,
        clients,
        DeleteAuditContext(outcome_status="manual", failure_class="", reason="manual"),
    )


def delete_failed_attempt_store(
    run_store: RunStore,
    allocation: MemoryStoreAllocation,
    clients: StoreBackendClients,
    audit: DeleteAuditContext,
    consumer_stores: Iterable[RunStore] = (),
) -> Mapping[str, Any]:
    """Deactivate the owner reference for a failed/blocked attempt and purge backends."""
    if audit.outcome_status not in {"failed", "blocked"}:
        raise MemoryStoreLifecycleError("failed-attempt delete requires failed or blocked outcome")
    stores = _collect_stores(run_store, consumer_stores)
    active, active_leases, lease_resource = _active_refs_and_leases(
        stores, allocation.memory_store_id
    )
    expected_reference = (allocation.run_id, allocation.purpose)
    unexpected = tuple(item for item in active if item[1:] != expected_reference)
    if unexpected or active_leases:
        raise MemoryStoreLifecycleError(
            "failed attempt memory store has other active consumers: "
            f"refs={unexpected} leases={active_leases} lease={lease_resource}"
        )
    run_store.add_memory_store_reference(
        allocation.memory_store_id,
        allocation.run_id,
        allocation.purpose,
        active=False,
    )
    reason = "attempt_blocked" if audit.outcome_status == "blocked" else "attempt_failed"
    return delete_audited(
        run_store,
        allocation,
        clients,
        DeleteAuditContext(
            outcome_status=audit.outcome_status,
            failure_class=audit.failure_class,
            reason=reason,
        ),
    )


def cleanup_failed_attempt_stores(
    run_store: RunStore,
    allocations: Iterable[MemoryStoreAllocation],
    request: FailedAttemptCleanupRequest,
    backend_factory: Callable[[MemoryStoreAllocation], Any],
) -> tuple[Mapping[str, Any], ...]:
    """Delete all stores belonging to one failed/blocked sample attempt."""
    if request.outcome_status not in {"failed", "blocked"}:
        raise ValueError("failed-attempt cleanup requires failed or blocked outcome")
    reason = "attempt_blocked" if request.outcome_status == "blocked" else "attempt_failed"
    audit = DeleteAuditContext(
        outcome_status=request.outcome_status,
        failure_class=request.failure_class,
        reason=reason,
    )
    results: list[Mapping[str, Any]] = []
    for allocation in allocations:
        try:
            with backend_factory(allocation) as backends:
                clients = StoreBackendClients(
                    redis_client=backends.redis_client,
                    elasticsearch_client=backends.elasticsearch_client,
                    milvus_client=backends.milvus_client,
                )
                result = delete_failed_attempt_store(run_store, allocation, clients, audit)
        except Exception as exc:
            record_delete_error(run_store, allocation, audit, exc)
            result = {
                "memory_store_id": allocation.memory_store_id,
                "ok": False,
                "error_type": exc.__class__.__name__,
                "error": str(exc)[:1000],
            }
        results.append(result)
    return tuple(results)


__all__ = [
    "DeleteAuditContext",
    "FailedAttemptCleanupRequest",
    "MemoryStoreLifecycleError",
    "StoreBackendClients",
    "cleanup_failed_attempt_stores",
    "delete_audited",
    "delete_failed_attempt_store",
    "delete_memory_store",
    "delete_store_backends",
    "record_delete_error",
]
