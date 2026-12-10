"""Unit tests for memory store manifest and method manifest identity contracts."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from mem_eval.common.contracts.memory_store import (
    BackendMeasurement,
    ElasticsearchMemoryLocator,
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreManifest,
    MemoryStoreMeasurements,
    MemoryStoreStatus,
    MilvusMemoryLocator,
    RedisMemoryLocator,
    ScopeIdentity,
    manifest_to_mapping,
    sanitize_backend_url,
)
from mem_eval.common.contracts.method_manifest import (
    MethodManifestError,
    materialize_method_manifest,
    materialize_method_sources,
    method_fingerprint,
)
from mem_eval.common.contracts.specs import (
    ChatModelSpec,
    DatasetSpec,
    EmbeddingModelSpec,
    MemorySpec,
    MethodManifest,
    PromptSpec,
    ProtocolSpec,
    TokenLimit,
    canonical_sha256,
)

_HASH = "a" * 64


def _make_allocation() -> MemoryStoreAllocation:
    scope = ScopeIdentity("org", "", "question-1", "", "")
    return MemoryStoreAllocation(
        schema_version=1,
        memory_store_id="a" * 64,
        run_id="run-1",
        sample_id=1,
        sample_attempt=1,
        purpose="sample",
        method_fingerprint="b" * 64,
        created_at="2026-10-26T00:00:00+00:00",
        scope=scope,
        redis=RedisMemoryLocator("redis://127.0.0.1:6379/0", 0, scope.redis_prefix),
        elasticsearch=ElasticsearchMemoryLocator("http://127.0.0.1:9200", ("i0", "i1", "i2")),
        milvus=MilvusMemoryLocator("http://127.0.0.1:19530", ("c0", "c1", "c2")),
    )


def _make_measurement(
    status: MeasurementStatus = MeasurementStatus.MEASURED,
    *,
    object_count: int | None = 1,
    storage_bytes: int | None = 10,
    error: str = "",
) -> BackendMeasurement:
    return BackendMeasurement(
        status=status,
        object_count=object_count,
        storage_bytes=storage_bytes,
        source="test",
        observed_at="2026-10-26T00:00:00+00:00",
        error=error,
    )


def _make_store_manifest(
    redis_measurement: BackendMeasurement | None = None,
) -> MemoryStoreManifest:
    return MemoryStoreManifest(
        schema_version=1,
        allocation=_make_allocation(),
        sealed_at="2026-10-26T00:01:00+00:00",
        sut_commit="c" * 40,
        adapter_contract_version="1",
        expected_unit_ids=("u1",),
        expected_unit_count=1,
        content_sha256="d" * 64,
        index_manifest_sha256="e" * 64,
        actual_unit_count=1,
        measurements=MemoryStoreMeasurements(
            redis=redis_measurement or _make_measurement(),
            elasticsearch=_make_measurement(),
            milvus=_make_measurement(),
        ),
    )


def _make_method_manifest(allowlist: dict[str, str]) -> MethodManifest:
    return MethodManifest(
        schema_version=1,
        method_id="longmemeval",
        method_version="1",
        dataset=DatasetSpec("longmemeval", "s", _HASH),
        protocol=ProtocolSpec("full-stack", "1"),
        memory=MemorySpec("jiuwen-memory", "1", _HASH, ("infer",)),
        prompts={"extract": PromptSpec("extract", "1", _HASH)},
        chat_models={
            "extract": ChatModelSpec("gpt-test", "high", max_tokens=TokenLimit(False)),
        },
        stage_request_profiles={"extract": "extract-v1"},
        embedding_model=EmbeddingModelSpec("bge-test", batch_size=16),
        request_contract_version="1",
        code_allowlist=allowlist,
    )


def test_redis_connection_url_has_single_database_path() -> None:
    scope = ScopeIdentity("org", "", "question-1", "", "")
    locator = RedisMemoryLocator("redis://127.0.0.1:6379/0?ssl=true", 19, scope.redis_prefix)
    assert locator.connection_url == "redis://127.0.0.1:6379/19?ssl=true"


def test_backend_identity_removes_credentials_and_secret_queries() -> None:
    identity = sanitize_backend_url(
        "redis://user:password@Redis.Example:6379/0?api_key=secret&ssl=true#fragment"
    )
    assert identity == "redis://redis.example:6379/0?ssl=true"


def test_manifest_mapping_is_canonical_and_secret_free() -> None:
    value = _make_store_manifest()
    first = manifest_to_mapping(value)
    second = manifest_to_mapping(value)
    assert canonical_sha256(first) == canonical_sha256(second)
    encoded = json.dumps(first, sort_keys=True).lower()
    assert "password" not in encoded
    assert "api_key" not in encoded
    assert "authorization" not in encoded


def test_unmeasured_backend_is_incomplete_even_with_zero_actual_units() -> None:
    value = _make_store_manifest(
        _make_measurement(
            MeasurementStatus.UNSUPPORTED,
            object_count=None,
            storage_bytes=None,
            error="client unavailable",
        )
    )
    incomplete = MemoryStoreManifest(**{**value.__dict__, "actual_unit_count": 0})
    assert incomplete.status() == MemoryStoreStatus.INCOMPLETE


def test_allowlisted_source_change_updates_fingerprint(tmp_path: Path) -> None:
    (tmp_path / "extract.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "retry.py").write_text("RETRIES = 1\n", encoding="utf-8")
    initial = materialize_method_manifest(
        _make_method_manifest({"extract.py": f"sha256:{_HASH}"}),
        tmp_path,
    )
    before = method_fingerprint(initial)
    (tmp_path / "extract.py").write_text("VALUE = 2\n", encoding="utf-8")
    changed = materialize_method_manifest(initial, tmp_path)
    assert before != method_fingerprint(changed)

    (tmp_path / "extract.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "retry.py").write_text("RETRIES = 99\n", encoding="utf-8")
    unchanged = materialize_method_manifest(initial, tmp_path)
    assert before == method_fingerprint(unchanged)


def test_missing_or_escaping_source_fails(tmp_path: Path) -> None:
    with pytest.raises(MethodManifestError):
        materialize_method_sources(tmp_path, ["missing.py"])
    with pytest.raises(MethodManifestError):
        materialize_method_sources(tmp_path, ["../outside.py"])


def test_materialization_is_deterministic(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    first = materialize_method_sources(tmp_path, ["a.py"])
    second = materialize_method_sources(tmp_path, ["a.py"])
    assert first == second
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", first["a.py"])
