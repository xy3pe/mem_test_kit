"""Read-only measurement of retained Redis, Elasticsearch, and Milvus stores."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from mem_eval.common.contracts.memory_store import (
    BackendMeasurement,
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreMeasurements,
)


def _observed_at() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _measure_redis(client: Any, allocation: MemoryStoreAllocation) -> BackendMeasurement:
    try:
        keys = list(client.scan_iter(match=f"{allocation.redis.scope_prefix}*", count=1000))
        size = 0
        sizes_measured = True
        for key in keys:
            try:
                value = client.memory_usage(key)
            except Exception:
                sizes_measured = False
                break
            if value is not None:
                size += int(value)
            else:
                sizes_measured = False
                break
        return BackendMeasurement(
            status=MeasurementStatus.MEASURED,
            object_count=len(keys),
            storage_bytes=size if sizes_measured else None,
            source="redis:scan_iter+memory_usage",
            observed_at=_observed_at(),
        )
    except Exception as exc:
        return BackendMeasurement(
            status=MeasurementStatus.ERROR,
            object_count=None,
            storage_bytes=None,
            source="redis:scan_iter+memory_usage",
            observed_at=_observed_at(),
            error=f"{type(exc).__name__}: {exc}"[:1000],
        )


def _measure_elasticsearch_per_index(
    client: Any,
    indexes: tuple[str, ...],
) -> tuple[int, int | None, int]:
    count = 0
    size: int | None = 0
    missing = 0
    for index in indexes:
        try:
            response = client.indices.stats(index=index)
        except Exception as index_exc:
            if _is_elasticsearch_not_found(index_exc):
                missing += 1
                continue
            raise
        index_count, index_size = _elasticsearch_stats(response)
        count += index_count
        if index_size is None:
            size = None
        elif size is not None:
            size += index_size
    return count, size, missing


def _measure_elasticsearch(
    client: Any,
    allocation: MemoryStoreAllocation,
) -> BackendMeasurement:
    try:
        try:
            response = client.indices.stats(index=list(allocation.elasticsearch.indexes))
        except Exception as exc:
            if not _is_elasticsearch_not_found(exc):
                raise
            count, size, missing = _measure_elasticsearch_per_index(
                client,
                allocation.elasticsearch.indexes,
            )
            source = "elasticsearch:indices.stats" + (f";missing={missing}" if missing else "")
        else:
            count, size = _elasticsearch_stats(response)
            source = "elasticsearch:indices.stats"
        return BackendMeasurement(
            status=MeasurementStatus.MEASURED,
            object_count=count,
            storage_bytes=None if size is None else int(size),
            source=source,
            observed_at=_observed_at(),
        )
    except Exception as exc:
        return BackendMeasurement(
            status=MeasurementStatus.ERROR,
            object_count=None,
            storage_bytes=None,
            source="elasticsearch:indices.stats",
            observed_at=_observed_at(),
            error=f"{type(exc).__name__}: {exc}"[:1000],
        )


def _elasticsearch_stats(response: Mapping[str, Any]) -> tuple[int, int | None]:
    total = response.get("_all", {}).get("total", {})
    docs = total.get("docs", {})
    store = total.get("store", {})
    size = store.get("size_in_bytes")
    return int(docs.get("count", 0)), None if size is None else int(size)


def _is_elasticsearch_not_found(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) == 404:
        return True
    info = getattr(exc, "info", None)
    return isinstance(info, Mapping) and info.get("status") == 404


def _milvus_count(client: Any, collection_name: str) -> int:
    stats = client.get_collection_stats(collection_name=collection_name)
    if isinstance(stats, Mapping):
        if "row_count" in stats:
            return int(stats["row_count"])
        data = stats.get("data")
        if isinstance(data, list) and data and isinstance(data[0], Mapping):
            return int(data[0].get("row_count", 0))
    raise ValueError(f"Milvus stats lack row_count for {collection_name}: {stats!r}")


def _measure_milvus(client: Any, allocation: MemoryStoreAllocation) -> BackendMeasurement:
    try:
        count = 0
        missing = 0
        for collection in allocation.milvus.collections:
            try:
                count += _milvus_count(client, collection)
            except Exception as exc:
                if "collection not found" not in str(exc).lower():
                    raise
                missing += 1
        return BackendMeasurement(
            status=MeasurementStatus.MEASURED,
            object_count=count,
            storage_bytes=None,
            source="milvus:get_collection_stats" + (f";missing={missing}" if missing else ""),
            observed_at=_observed_at(),
        )
    except Exception as exc:
        return BackendMeasurement(
            status=MeasurementStatus.ERROR,
            object_count=None,
            storage_bytes=None,
            source="milvus:get_collection_stats",
            observed_at=_observed_at(),
            error=f"{type(exc).__name__}: {exc}"[:1000],
        )


def measure_memory_store(
    allocation: MemoryStoreAllocation,
    *,
    redis_client: Any = None,
    elasticsearch_client: Any = None,
    milvus_client: Any = None,
) -> MemoryStoreMeasurements:
    """Measure object counts and storage bytes across configured backend clients."""
    if not isinstance(allocation, MemoryStoreAllocation):
        raise TypeError("allocation must be MemoryStoreAllocation")
    unavailable = BackendMeasurement(
        status=MeasurementStatus.UNSUPPORTED,
        object_count=None,
        storage_bytes=None,
        source="client:unavailable",
        observed_at=_observed_at(),
        error="backend client was not configured",
    )
    return MemoryStoreMeasurements(
        redis=(
            _measure_redis(redis_client, allocation) if redis_client is not None else unavailable
        ),
        elasticsearch=(
            _measure_elasticsearch(elasticsearch_client, allocation)
            if elasticsearch_client is not None
            else unavailable
        ),
        milvus=(
            _measure_milvus(milvus_client, allocation) if milvus_client is not None else unavailable
        ),
    )


__all__ = ["measure_memory_store"]
