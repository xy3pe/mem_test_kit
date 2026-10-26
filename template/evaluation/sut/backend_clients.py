"""Runtime backend clients used for memory-store measurement and deletion."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from ..contracts.memory_store import MemoryStoreAllocation


@dataclass(frozen=True)
class MemoryStoreBackends:
    redis_client: object
    elasticsearch_client: object
    milvus_client: object


def _redis_url(allocation: MemoryStoreAllocation) -> str:
    override = os.getenv("REDIS_URL", "").strip()
    if override:
        return override
    return f"{allocation.redis.url_identity.rstrip('/')}/{allocation.redis.database}"


def _elasticsearch_url(allocation: MemoryStoreAllocation) -> str:
    return (
        os.getenv("ES_URL", "").strip()
        or allocation.elasticsearch.endpoint_identity
    )


def _milvus_uri(allocation: MemoryStoreAllocation) -> str:
    return os.getenv("MEM2_MILVUS_URI", "").strip() or allocation.milvus.uri_identity


@contextmanager
def open_memory_store_backends(
    allocation: MemoryStoreAllocation,
) -> Iterator[MemoryStoreBackends]:
    """Open clients for one manifest locator set and close them deterministically."""

    from elasticsearch import Elasticsearch
    from pymilvus import MilvusClient
    from redis import Redis

    redis_client = Redis.from_url(_redis_url(allocation), decode_responses=False)
    elasticsearch_client = Elasticsearch(_elasticsearch_url(allocation))
    milvus_client = MilvusClient(uri=_milvus_uri(allocation))
    try:
        yield MemoryStoreBackends(
            redis_client=redis_client,
            elasticsearch_client=elasticsearch_client,
            milvus_client=milvus_client,
        )
    finally:
        close = getattr(redis_client, "close", None)
        if callable(close):
            close()
        close = getattr(elasticsearch_client, "close", None)
        if callable(close):
            close()
        close = getattr(milvus_client, "close", None)
        if callable(close):
            close()
