# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only Explorer clients for sealed Redis/Elasticsearch/Milvus evaluation allocations."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from mem_eval.common.contracts.memory_store import MemoryStoreAllocation

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,511}")
_INDEX = re.compile(r"[a-z0-9][a-z0-9._-]{0,254}")
_COLLECTION = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,254}")
_PAGE_SIZE = 20
_PREVIEW_BYTES = 64 * 1024
_MILVUS_WINDOW = 10_000


class BackendError(RuntimeError):
    """A configured local backend could not serve a read."""


def local_url(url: str, scheme: str) -> str:
    """Validate that a diagnostic backend endpoint targets loopback only."""
    parts = urlsplit(url)
    invalid = (
        parts.scheme != scheme
        or parts.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or (scheme == "http" and parts.path not in ("", "/"))
        or (scheme == "redis" and not re.fullmatch(r"/[0-9]+", parts.path))
    )
    if invalid:
        raise ValueError("浏览器只支持已登记的回环服务地址")
    return url.rstrip("/")


def _preview(raw: bytes) -> dict[str, Any]:
    return {
        "text": raw[:_PREVIEW_BYTES].decode("utf-8", errors="replace"),
        "truncated": len(raw) > _PREVIEW_BYTES,
    }


def _validate_id(payload: Mapping[str, Any], label: str) -> str | None:
    record_id = payload.get("id")
    if "id" in payload and (not isinstance(record_id, str) or not _NAME.fullmatch(record_id)):
        raise ValueError(f"invalid {label}")
    return record_id


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _filter_redis_keys(redis: Any, keys: list[bytes], prefix: str, query: str) -> list[bytes]:
    matches: list[bytes] = []
    for start in range(0, len(keys), _PAGE_SIZE):
        batch = keys[start : start + _PAGE_SIZE]
        with redis.pipeline(transaction=False) as pipeline:
            for key in batch:
                pipeline.getrange(key, 0, _PREVIEW_BYTES - 1)
            values = pipeline.execute()
        for key, raw in zip(batch, values, strict=True):
            if not raw:
                continue
            key_text = key.decode()[len(prefix) :].casefold()
            raw_text = raw.decode(errors="replace").casefold()
            if query in key_text or query in raw_text:
                matches.append(key)
    return matches


@dataclass(frozen=True)
class BackendViews:
    """Scoped read-only diagnostic browser over Redis, Elasticsearch, and Milvus."""

    allocation: MemoryStoreAllocation
    layer: int = 2

    def __post_init__(self) -> None:
        if not _is_strict_int(self.layer) or not 0 <= self.layer <= 2:
            raise ValueError("索引层必须是 L0、L1 或 L2")
        if not _INDEX.fullmatch(self.es_index) or not _COLLECTION.fullmatch(self.milvus_collection):
            raise ValueError("存储清单中的索引或集合名称无效")
        if self.allocation.redis.scope_prefix != self.allocation.scope.redis_prefix:
            raise ValueError("Redis 命名空间与任务不一致")

    @property
    def es_index(self) -> str:
        return self.allocation.elasticsearch.indexes[self.layer]

    @property
    def milvus_collection(self) -> str:
        return self.allocation.milvus.collections[self.layer]

    def describe(self) -> dict[str, Any]:
        return {
            "scope": asdict(self.allocation.scope),
            "redis": True,
            "elasticsearch": True,
            "milvus": True,
            "index": self.es_index,
            "milvus_collection": self.milvus_collection,
            "indexes": self.allocation.elasticsearch.indexes,
            "collections": self.allocation.milvus.collections,
        }

    def redis(self, payload: dict[str, Any]) -> dict[str, Any]:
        if set(payload) - {"id", "offset", "query"}:
            raise ValueError("expected a Redis query, offset or record ID")
        record_id = _validate_id(payload, "record ID")
        query = payload.get("query", "")
        offset = payload.get("offset", 0)
        if not isinstance(query, str) or len(query) > 1000:
            raise ValueError("expected a query of at most 1000 characters")
        if not _is_strict_int(offset) or offset < 0:
            raise ValueError("invalid Redis offset")
        prefix = self.allocation.scope.redis_prefix + "/memory/"
        return self._query_redis(prefix, record_id, query.strip().casefold(), offset)

    def _query_redis(
        self,
        prefix: str,
        record_id: str | None,
        query: str,
        offset: int,
    ) -> dict[str, Any]:
        try:
            from redis import Redis
            from redis.exceptions import RedisError
        except ImportError as exc:
            raise BackendError("Redis client unavailable") from exc
        try:
            with Redis.from_url(
                local_url(self.allocation.redis.connection_url, "redis"),
                socket_timeout=5,
                socket_connect_timeout=5,
            ) as redis:
                if record_id:
                    raw = redis.getrange(prefix + record_id, 0, _PREVIEW_BYTES)
                    if not raw:
                        raise FileNotFoundError("Redis record", record_id)
                    return {"id": record_id, "key": prefix + record_id, **_preview(raw)}
                escaped = re.sub(r"([\\*?\[\]])", r"\\\1", prefix)
                keys = sorted(set(redis.scan_iter(match=escaped + "*", count=512)))
                if query:
                    keys = _filter_redis_keys(redis, keys, prefix, query)
        except (RedisError, OverflowError, ValueError) as exc:
            raise BackendError("Redis diagnostic read failed") from exc
        next_offset = offset + _PAGE_SIZE
        return {
            "items": [{"id": key.decode()[len(prefix) :]} for key in keys[offset:next_offset]],
            "count": len(keys),
            "next": next_offset if next_offset < len(keys) else None,
        }

    def elasticsearch(
        self,
        payload: dict[str, Any],
        *,
        search_limit: int | None = None,
    ) -> dict[str, Any]:
        if set(payload) - {"id", "offset", "query"}:
            raise ValueError("expected an Elasticsearch query, offset or document ID")
        record_id = _validate_id(payload, "document ID")
        query = payload.get("query", "")
        offset = payload.get("offset", 0)
        max_query_len = 4000 if search_limit is not None else 1000
        if not isinstance(query, str) or len(query) > max_query_len:
            raise ValueError("查询文本过长")
        if not _is_strict_int(offset) or not 0 <= offset <= 10_000 - _PAGE_SIZE:
            raise ValueError("invalid Elasticsearch offset")
        body = self._build_es_query(record_id, query, offset, search_limit)
        result = self._execute_es_search(body)
        return self._format_es_result(result, record_id, offset, search_limit)

    def _build_es_query(
        self,
        record_id: str | None,
        query: str,
        offset: int,
        search_limit: int | None,
    ) -> dict[str, Any]:
        scope = asdict(self.allocation.scope)
        filters: list[dict[str, Any]] = [
            {"term": {f"scope.{field}": value}} for field, value in scope.items()
        ]
        if record_id:
            filters.append({"term": {"logical_id": record_id}})
        predicate: dict[str, Any] = {"filter": filters}
        if query and not record_id:
            predicate["must"] = [{"match": {"text": query}}]
        body: dict[str, Any] = {
            "query": {"bool": predicate},
            "size": 1 if record_id else _PAGE_SIZE,
        }
        if not record_id:
            body.update(
                {
                    "from": offset,
                    "track_total_hits": True,
                    "_source": ["logical_id"],
                    "sort": ["_score", {"logical_id": "asc"}],
                }
            )
        if search_limit is not None:
            body.update(
                size=search_limit,
                _source=["logical_id", "text", "metadata.unit_id"],
            )
        return body

    def _execute_es_search(self, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=5, trust_env=False) as client:
                base = local_url(self.allocation.elasticsearch.endpoint_identity, "http")
                response = client.post(f"{base}/{self.es_index}/_search", json=dict(body))
                if response.status_code == 404:
                    raise FileNotFoundError("Elasticsearch index", self.es_index)
                return dict(response.raise_for_status().json()["hits"])
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise BackendError("Elasticsearch diagnostic read failed") from exc

    @staticmethod
    def _format_es_result(
        result: Mapping[str, Any],
        record_id: str | None,
        offset: int,
        search_limit: int | None,
    ) -> dict[str, Any]:
        hits = result["hits"]
        if record_id:
            if not hits:
                raise FileNotFoundError("Elasticsearch document", record_id)
            hit = hits[0]
            raw = json.dumps(hit["_source"], ensure_ascii=False, indent=2).encode()
            return {"id": record_id, "key": hit["_id"], **_preview(raw)}
        if search_limit is not None:
            return {
                "items": [
                    {
                        "unit_id": (hit["_source"].get("metadata") or {}).get("unit_id")
                        or hit["_source"]["logical_id"],
                        "content": hit["_source"].get("text", ""),
                        "score": hit["_score"],
                    }
                    for hit in hits
                ],
                "count": result["total"]["value"],
            }
        count = result["total"]["value"]
        next_offset = offset + len(hits)
        return {
            "items": [{"id": hit["_source"]["logical_id"], "score": hit["_score"]} for hit in hits],
            "count": count,
            "next": next_offset if hits and next_offset < min(count, 10_000) else None,
        }

    def milvus(self, payload: dict[str, Any]) -> dict[str, Any]:
        if set(payload) - {"id", "offset", "query"}:
            raise ValueError("expected a Milvus query, offset or record ID")
        detail = "id" in payload
        logical_id = payload.get("id", payload.get("query", ""))
        offset = payload.get("offset", 0)
        if not isinstance(logical_id, str) or len(logical_id) > 1000:
            raise ValueError("invalid Milvus record ID")
        if detail and not logical_id:
            raise ValueError("invalid Milvus record ID")
        if not _is_strict_int(offset) or not 0 <= offset <= _MILVUS_WINDOW - _PAGE_SIZE:
            raise ValueError("invalid Milvus offset")
        rows = self._query_milvus(logical_id, offset, detail=detail)
        if detail:
            if not rows:
                raise FileNotFoundError("Milvus record", logical_id)
            row = dict(rows[0])
            row["vector"] = [float(coordinate) for coordinate in row["vector"]]
            raw = json.dumps(row, ensure_ascii=False, indent=2).encode()
            return {"id": logical_id, "key": row["id"], **_preview(raw)}
        return {
            "items": [{"id": row["logical_id"]} for row in rows[:_PAGE_SIZE]],
            "next": offset + _PAGE_SIZE if len(rows) > _PAGE_SIZE else None,
        }

    def _query_milvus(
        self,
        logical_id: str,
        offset: int,
        *,
        detail: bool,
    ) -> list[Mapping[str, Any]]:
        scope = asdict(self.allocation.scope)
        fields_map = {f"scope_{field}": value for field, value in scope.items()}
        if logical_id:
            fields_map["logical_id"] = logical_id
        predicate = " && ".join(
            f"{field} == {json.dumps(value, ensure_ascii=False)}"
            for field, value in fields_map.items()
        )
        output_fields = ["logical_id"]
        if detail:
            output_fields += ["id", "vector", "metadata", *(f"scope_{dim}" for dim in scope)]
        limit = 1 if detail else min(_PAGE_SIZE + 1, _MILVUS_WINDOW - offset)
        try:
            from pymilvus import MilvusClient
            from pymilvus.exceptions import MilvusException
        except ImportError as exc:
            raise BackendError("Milvus client unavailable") from exc
        try:
            client = MilvusClient(
                uri=local_url(self.allocation.milvus.uri_identity, "http"),
                timeout=5,
            )
            try:
                return list(
                    client.query(
                        self.milvus_collection,
                        filter=predicate,
                        output_fields=output_fields,
                        limit=limit,
                        offset=0 if detail else offset,
                        timeout=5,
                        consistency_level="Strong",
                    )
                )
            finally:
                client.close()
        except (MilvusException, ValueError) as exc:
            raise BackendError("Milvus diagnostic read failed") from exc


__all__ = ["BackendError", "BackendViews", "local_url"]
