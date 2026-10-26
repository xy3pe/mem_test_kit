"""Read-only measurement of retained Redis, Elasticsearch, and Milvus stores."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from ..contracts.memory_store import (
    BackendMeasurement,
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreMeasurements,
)


def _observed_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _measure_redis(client: Any, allocation: MemoryStoreAllocation) -> BackendMeasurement:
    try:
        keys = list(
            client.scan_iter(
                match=f"{allocation.redis.scope_prefix}*",
                count=1000,
            )
        )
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


def _measure_elasticsearch(
    client: Any, allocation: MemoryStoreAllocation
) -> BackendMeasurement:
    try:
        response = client.indices.stats(index=list(allocation.elasticsearch.indexes))
        total = response.get("_all", {}).get("total", {})
        docs = total.get("docs", {})
        store = total.get("store", {})
        count = int(docs.get("count", 0))
        size = store.get("size_in_bytes")
        return BackendMeasurement(
            status=MeasurementStatus.MEASURED,
            object_count=count,
            storage_bytes=None if size is None else int(size),
            source="elasticsearch:indices.stats",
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


def _milvus_count(client: Any, collection_name: str) -> int:
    stats = client.get_collection_stats(collection_name=collection_name)
    if isinstance(stats, Mapping):
        if "row_count" in stats:
            return int(stats["row_count"])
        data = stats.get("data")
        if isinstance(data, list) and data and isinstance(data[0], Mapping):
            return int(data[0].get("row_count", 0))
    raise ValueError(f"Milvus stats lack row_count for {collection_name}: {stats!r}")


def _measure_milvus(
    client: Any, allocation: MemoryStoreAllocation
) -> BackendMeasurement:
    try:
        count = sum(
            _milvus_count(client, collection)
            for collection in allocation.milvus.collections
        )
        return BackendMeasurement(
            status=MeasurementStatus.MEASURED,
            object_count=count,
            storage_bytes=None,
            source="milvus:get_collection_stats",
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
            _measure_redis(redis_client, allocation)
            if redis_client is not None
            else unavailable
        ),
        elasticsearch=(
            _measure_elasticsearch(elasticsearch_client, allocation)
            if elasticsearch_client is not None
            else unavailable
        ),
        milvus=(
            _measure_milvus(milvus_client, allocation)
            if milvus_client is not None
            else unavailable
        ),
    )
