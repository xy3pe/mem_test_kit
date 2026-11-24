# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Redis KV backend with a derived per-scope lexicographic prefix index.

The complete business key remains the source of truth.  A Sorted Set per scope
indexes logical keys only, so ``scan(scope, prefix)`` no longer walks the global
Redis keyspace.  The index is derived data and must be completed by
``prefix_index.py backfill`` before the API starts.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    HealthCheckError,
    NotFoundError,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, Scope
from jiuwen_memory.storage._support import (
    read_ssl_config,
    reject_url_tls_params,
    require_tls_scheme,
    scope_segments,
    wrap_backend,
)
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.kv import KVStore, KvProducer
from jiuwen_memory.storage.kv_impl.memory_list import list_memory_entries
from jiuwen_memory.storage.types import KVMemoryListResult

INDEX_STATE_KEY = "!aml-kv-index-state-v1"
SCOPE_REGISTRY_KEY = "!aml-kv-scopes-v1"
INDEX_KEY_PREFIX = "!aml-kv-index-v1:"
INDEX_STATE_VERSION = "1"


def scope_json_bytes(scope: Scope) -> bytes:
    """Return the canonical JSON representation of the five scope segments."""

    return json.dumps(
        scope_segments(scope), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def scope_index_key(scope: Scope) -> str:
    """Return the Sorted Set key derived from one scope."""

    digest = hashlib.sha256(scope_json_bytes(scope)).hexdigest()
    return f"{INDEX_KEY_PREFIX}{digest}"


def index_state_key() -> str:
    return INDEX_STATE_KEY


def scope_registry_key() -> str:
    return SCOPE_REGISTRY_KEY


def is_reserved_index_key(key: str | bytes) -> bool:
    value = key.decode("utf-8") if isinstance(key, bytes) else key
    return (
        value == INDEX_STATE_KEY
        or value == SCOPE_REGISTRY_KEY
        or value.startswith(INDEX_KEY_PREFIX)
    )


def index_key_from_scope_json(value: bytes) -> str:
    """Return the index key for canonical scope JSON bytes."""

    return f"{INDEX_KEY_PREFIX}{hashlib.sha256(value).hexdigest()}"


@dataclass(frozen=True)
class IndexState:
    payload_key_count: int


def parse_index_state(raw: bytes | None) -> IndexState:
    """Parse and strictly validate the completed-index marker."""

    if raw is None:
        raise BackendError("redis prefix index state is missing")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackendError("redis prefix index state is invalid JSON") from exc
    if not isinstance(value, dict) or set(value) != {
        "payload_key_count",
        "state",
        "version",
    }:
        raise BackendError("redis prefix index state fields are invalid")
    if value["version"] != INDEX_STATE_VERSION:
        raise BackendError("redis prefix index state version is unsupported")
    if value["state"] != "complete":
        raise BackendError("redis prefix index state is not complete")
    count = value["payload_key_count"]
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise BackendError("redis prefix index payload_key_count is invalid")
    return IndexState(payload_key_count=count)


def canonical_index_state(payload_key_count: int) -> bytes:
    return json.dumps(
        {
            "payload_key_count": payload_key_count,
            "state": "complete",
            "version": INDEX_STATE_VERSION,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


_WRITE_SCRIPT = """
local written
if ARGV[4] == "NX" then
  if ARGV[5] == "0" then
    written = redis.call("SET", KEYS[1], ARGV[1], "NX")
  else
    written = redis.call("SET", KEYS[1], ARGV[1], "NX", "PX", ARGV[5])
  end
elseif ARGV[4] == "XX" then
  if ARGV[5] == "0" then
    written = redis.call("SET", KEYS[1], ARGV[1], "XX")
  else
    written = redis.call("SET", KEYS[1], ARGV[1], "XX", "PX", ARGV[5])
  end
else
  return redis.error_reply("unsupported SET mode")
end
if written then
  redis.call("ZADD", KEYS[2], "0", ARGV[2])
  redis.call("SADD", KEYS[3], ARGV[3])
  return 1
end
return 0
"""


_DELETE_SCRIPT = """
local deleted = redis.call("DEL", KEYS[1])
redis.call("ZREM", KEYS[2], ARGV[1])
if redis.call("ZCARD", KEYS[2]) == 0 then
  redis.call("DEL", KEYS[2])
  redis.call("SREM", KEYS[3], ARGV[2])
end
return deleted
"""


_CLEAN_MISSING_SCRIPT = """
if redis.call("EXISTS", KEYS[1]) == 0 then
  redis.call("ZREM", KEYS[2], ARGV[1])
  if redis.call("ZCARD", KEYS[2]) == 0 then
    redis.call("DEL", KEYS[2])
    redis.call("SREM", KEYS[3], ARGV[2])
  end
end
return 0
"""


_CLEAN_EMPTY_SCOPE_SCRIPT = """
if redis.call("ZCARD", KEYS[1]) == 0 then
  redis.call("DEL", KEYS[1])
  redis.call("SREM", KEYS[2], ARGV[1])
end
return 0
"""


def _decode_scope_segment(segment: str) -> str:
    return "" if segment == "_" else segment


def _scope_from_json(raw: bytes) -> Scope:
    try:
        segments = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackendError("redis scope registry entry is invalid JSON") from exc
    if (
        not isinstance(segments, list)
        or len(segments) != 5
        or any(not isinstance(segment, str) for segment in segments)
    ):
        raise BackendError("redis scope registry entry must contain five strings")
    org, space, user, agent, session = (
        _decode_scope_segment(segment) for segment in segments
    )
    return Scope(org=org, space=space, user=user, agent=agent, session=session)


class RedisKVStore(KVStore):
    """Redis KV backend whose scope scans use a derived local prefix index."""

    def __init__(
        self,
        *,
        url: str | None = None,
        host: str = "localhost",
        port: int = 6379,
        db: int = 0,
        password: str | None = None,
        config_source=None,
        config_namespace: str = "kv_store",
        **options: Any,
    ) -> None:
        self._fallback_url = url
        self._fallback_host = host
        self._fallback_port = int(port)
        self._fallback_db = int(db)
        self._fallback_password = password
        self._config_source = config_source
        self._config_namespace = config_namespace
        self._options = dict(options)
        self._client: Any = None
        self._client_fingerprint: object | None = None
        self._index_validated_fingerprint: object | None = None

    @property
    def client(self) -> Any:
        """Lazily create a binary Redis client for the current binding."""

        key = self._client_key()
        if self._client is not None and self._client_fingerprint == key:
            return self._client
        try:
            import redis
        except ImportError as exc:
            raise BackendError(
                "redis client not installed (pip install redis)"
            ) from exc
        with wrap_backend("redis connect"):
            if key[0] == "url":
                self._client = redis.Redis.from_url(
                    key[1], decode_responses=False, **self._options
                )
            else:
                conn = self._resolved_host_conn()
                self._client = redis.Redis(decode_responses=False, **conn)
        self._client_fingerprint = key
        self._index_validated_fingerprint = None
        return self._client

    @staticmethod
    def _namespaced(scope: Scope, key: str) -> str:
        return ":".join((*scope_segments(scope), key))

    @staticmethod
    def _px(ttl: float) -> int | None:
        return int(ttl * 1000) if ttl and ttl > 0 else None

    def _ensure_index_ready(self) -> None:
        fingerprint = self._client_key()
        if self._index_validated_fingerprint == fingerprint:
            return
        state = parse_index_state(self.client.get(index_state_key()))
        registry_type = self.client.type(scope_registry_key())
        if registry_type not in (b"set", b"none"):
            raise BackendError("redis scope registry has an unexpected type")
        if state.payload_key_count:
            if registry_type == b"set":
                for raw_scope in self.client.smembers(scope_registry_key()):
                    index_key = index_key_from_scope_json(raw_scope)
                    if self.client.type(index_key) != b"zset":
                        raise BackendError("redis scope index has an unexpected type")
        self._index_validated_fingerprint = fingerprint

    def store_type(self) -> StoreType:
        return StoreType.KV

    def health(self) -> None:
        try:
            ok = self.client.ping()
        except Exception as exc:
            raise HealthCheckError(f"redis ping failed: {exc}") from exc
        if not ok:
            raise HealthCheckError("redis ping returned falsy")

    def _write(
        self, scope: Scope, key: str, value: bytes, ttl: float, mode: str
    ) -> bool:
        return bool(
            self.client.eval(
                _WRITE_SCRIPT,
                3,
                self._namespaced(scope, key),
                scope_index_key(scope),
                scope_registry_key(),
                value,
                key,
                scope_json_bytes(scope),
                mode,
                self._px(ttl) or 0,
            )
        )

    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        with wrap_backend(f"redis insert {key!r}"):
            written = self._write(scope, key, value, ttl, "NX")
        if not written:
            raise ConflictError(entity="key", key=key)

    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        with wrap_backend(f"redis update {key!r}"):
            written = self._write(scope, key, value, ttl, "XX")
        if not written:
            raise NotFoundError(entity="key", key=key)

    def delete(self, scope: Scope, key: str) -> None:
        with wrap_backend(f"redis delete {key!r}"):
            self.client.eval(
                _DELETE_SCRIPT,
                3,
                self._namespaced(scope, key),
                scope_index_key(scope),
                scope_registry_key(),
                key,
                scope_json_bytes(scope),
            )

    def get(self, scope: Scope, key: str) -> bytes:
        with wrap_backend(f"redis get {key!r}"):
            value = self.client.get(self._namespaced(scope, key))
        if value is None:
            raise NotFoundError(entity="key", key=key)
        return value

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        if not keys:
            return []
        namespaced = [self._namespaced(scope, key) for key in keys]
        with wrap_backend(f"redis mget {len(keys)} keys"):
            values = self.client.mget(namespaced)
        out: list[bytes] = []
        for key, value in zip(keys, values):
            if value is None:
                raise NotFoundError(entity="key", key=key)
            out.append(value)
        return out

    def exists(self, scope: Scope, key: str) -> bool:
        with wrap_backend(f"redis exists {key!r}"):
            return self.client.exists(self._namespaced(scope, key)) > 0

    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        """Return keys in one scope without scanning the global keyspace."""

        index_key = scope_index_key(scope)
        namespace = ":".join(scope_segments(scope)) + ":"
        with wrap_backend(f"redis scan {prefix!r}"):
            self._ensure_index_ready()
            if prefix:
                prefix_bytes = prefix.encode("utf-8")
                members = self.client.zrangebylex(
                    index_key,
                    min=b"[" + prefix_bytes,
                    max=b"[" + prefix_bytes + b"\xff",
                )
            else:
                members = self.client.zrangebylex(index_key, min=b"-", max=b"+")
            if not members:
                return []
            full_keys = [namespace.encode("utf-8") + member for member in members]
            values = self.client.mget(full_keys)

        missing: list[tuple[bytes, bytes]] = []
        out: list[tuple[str, bytes]] = []
        for member, full_key, value in zip(members, full_keys, values):
            if value is None:
                missing.append((member, full_key))
                continue
            try:
                logical_key = member.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise BackendError("redis KV key is not UTF-8") from exc
            out.append((logical_key, value))

        if missing:
            with wrap_backend("redis clean stale prefix index members"):
                pipeline = self.client.pipeline(transaction=False)
                for member, full_key in missing:
                    pipeline.eval(
                        _CLEAN_MISSING_SCRIPT,
                        3,
                        full_key,
                        index_key,
                        scope_registry_key(),
                        member,
                        scope_json_bytes(scope),
                    )
                pipeline.execute()
        return out

    def list(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        filters: FilterExpr | None = None,
        extensions: dict[str, str] | None = None,
    ) -> KVMemoryListResult:
        return list_memory_entries(
            self.scan(scope, MEMORY_KEY_PREFIX),
            offset=offset,
            limit=limit,
            memory_types=memory_types,
            filters=filters,
            extensions=extensions,
        )

    def scopes(self) -> list[Scope]:
        """Enumerate scopes from the derived registry, never by global SCAN."""

        with wrap_backend("redis scopes"):
            self._ensure_index_ready()
            registered = self.client.smembers(scope_registry_key())
            scopes = [(raw, _scope_from_json(raw), index_key_from_scope_json(raw))
                      for raw in registered]
            if scopes:
                cards = self.client.pipeline(transaction=False)
                for _raw, _scope, index_key in scopes:
                    cards.zcard(index_key)
                counts = cards.execute()
                cleanup = self.client.pipeline(transaction=False)
                cleanup_count = 0
                for (raw, _scope, index_key), count in zip(scopes, counts):
                    if count == 0:
                        cleanup.eval(
                            _CLEAN_EMPTY_SCOPE_SCRIPT,
                            2,
                            index_key,
                            scope_registry_key(),
                            raw,
                        )
                        cleanup_count += 1
                if cleanup_count:
                    cleanup.execute()
                scopes = [
                    (raw, scope, index_key)
                    for (raw, scope, index_key), count in zip(scopes, counts)
                    if count > 0
                ]
        return [scope for _raw, scope, _index in scopes]

    def _resolved_url(self) -> str | None:
        from jiuwen_memory.config.binding import resolve_connection_url

        return resolve_connection_url(
            self._config_source,
            namespace=self._config_namespace,
            field="url",
            fallback=self._fallback_url,
        )

    def _resolved_host_conn(self) -> dict[str, Any]:
        from jiuwen_memory.config.active import resolve_bound_value

        host = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="host",
            fallback=self._fallback_host,
        ) or self._fallback_host
        port_raw = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="port",
            fallback=str(self._fallback_port),
        )
        db_raw = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="db",
            fallback=str(self._fallback_db),
        )
        password = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="password",
            fallback=self._fallback_password,
        )
        return {
            "host": host,
            "port": int(port_raw) if port_raw is not None else self._fallback_port,
            "db": int(db_raw) if db_raw is not None else self._fallback_db,
            "password": password if password not in (None, "") else self._fallback_password,
            **self._options,
        }

    def _client_key(self) -> object:
        url = self._resolved_url()
        if url:
            return ("url", url)
        conn = self._resolved_host_conn()
        return (
            "host",
            conn["host"],
            conn["port"],
            conn["db"],
            conn.get("password"),
        )


@KvProducer.register("redis")
def _build(config):
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    url = Factory.require_param(config, "url", backend="redis KV")
    ssl = read_ssl_config(config, backend="redis KV")
    options: dict[str, Any] = {}
    if ssl.verify:
        require_tls_scheme(url, expected="rediss", component="redis KV", param="url")
        reject_url_tls_params(url, backend="redis KV", param="url")
        options["ssl_ca_certs"] = ssl.ca_cert
    return RedisKVStore(
        url=url,
        host=Factory.cfg_get(config, "host", "localhost"),
        port=Factory.cfg_get(config, "port", 6379),
        db=Factory.cfg_get(config, "db", 0),
        password=Factory.cfg_get(config, "password"),
        config_source=ConfigSourceProducer.get_cached("default"),
        **options,
    )
