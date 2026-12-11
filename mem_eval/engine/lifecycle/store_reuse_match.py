"""Models, payload validation, and locator matching for fail-closed memory store reuse."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.memory_store import (
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreManifest,
    MemoryStoreStatus,
    ScopeIdentity,
    manifest_content_sha256,
    sanitize_backend_url,
)
from mem_eval.common.contracts.specs import ArtifactRef
from mem_eval.common.hashing import sha256_file
from mem_eval.sut.observer import OBSERVER_SNAPSHOT_SCHEMA_VERSION, snapshot_value

READONLY_REUSE_PURPOSE = "readonly-reuse"


class MemoryStoreReuseError(RuntimeError):
    """A source store cannot be reused without changing evaluation semantics."""


@dataclass(frozen=True)
class MemoryStoreReuseRequest:
    """Validated reference to a terminal source run for read-only sample reuse."""

    result_root: str | Path
    source_run_id: str

    def __post_init__(self) -> None:
        root = Path(self.result_root).expanduser().resolve()
        if not isinstance(self.source_run_id, str) or not self.source_run_id.strip():
            raise MemoryStoreReuseError("source run id must be a non-empty string")
        object.__setattr__(self, "result_root", root)
        object.__setattr__(self, "source_run_id", self.source_run_id.strip())


def memory_store_reuse_request(
    result_root: str | None,
    source_run_id: str | None,
) -> MemoryStoreReuseRequest | None:
    """Build an optional reuse request when both result_root and source_run_id are given."""
    result = (result_root or "").strip()
    run_id = (source_run_id or "").strip()
    if bool(result) != bool(run_id):
        raise ValueError("memory store reuse result and run id must be provided together")
    return MemoryStoreReuseRequest(result, run_id) if result else None


@dataclass(frozen=True)
class CanonicalHistoryReuseQuery:
    """Lookup criteria for resolving a reusable canonical history build."""

    source_result_root: str | Path
    source_run_id: str
    history_id: str
    expected_history_sha256: str
    sut_commit: str


@dataclass(frozen=True)
class ReuseRecordContext:
    """Target run/sample identity and live backend measurements for reuse record output."""

    run_id: str
    sample_id: int
    sample_attempt: int
    live_measurements: Mapping[str, Any]


@dataclass(frozen=True)
class ResolvedMemoryStoreReuse:
    """Verified source sample memory store and ingest payload ready for read-only reuse."""

    request: MemoryStoreReuseRequest
    allocation: MemoryStoreAllocation
    source_allocation: MemoryStoreAllocation
    manifest: MemoryStoreManifest
    locator_adjustments: Mapping[str, Any]
    manifest_artifact_path: str
    manifest_sha256: str
    source_sample_attempt: int
    source_run_status: str
    source_task_id: str
    source_stage_execution_id: str
    source_stage_input_sha256: str
    source_artifact: ArtifactRef
    ingest_payload: Mapping[str, Any]
    content_hash_compatibility: str

    @property
    def memory_store_id(self) -> str:
        return self.allocation.memory_store_id

    @property
    def source_scope(self) -> ScopeIdentity:
        return self.allocation.scope

    @property
    def checkpoint_identity(self) -> Mapping[str, Any]:
        return {
            "schema_version": 1,
            "source_run_id": self.request.source_run_id,
            "source_run_status": self.source_run_status,
            "source_sample_attempt": self.source_sample_attempt,
            "source_task_id": self.source_task_id,
            "source_stage_execution_id": self.source_stage_execution_id,
            "source_stage_input_sha256": self.source_stage_input_sha256,
            "source_ingest_artifact_path": self.source_artifact.path,
            "source_ingest_artifact_sha256": self.source_artifact.sha256,
            "memory_store_id": self.memory_store_id,
            "manifest_artifact_path": self.manifest_artifact_path,
            "manifest_sha256": self.manifest_sha256,
            "content_hash_compatibility": self.content_hash_compatibility,
            "effective_allocation": snapshot_value(self.allocation),
        }

    @property
    def evidence(self) -> Mapping[str, Any]:
        return {
            **self.checkpoint_identity,
            "source_result_root": str(self.request.result_root),
            "source_sut_commit": self.manifest.sut_commit,
            "source_adapter_contract_version": self.manifest.adapter_contract_version,
            "source_allocation": snapshot_value(self.source_allocation),
            "source_manifest_allocation": snapshot_value(self.manifest.allocation),
            "effective_allocation": snapshot_value(self.allocation),
            "locator_adjustments": snapshot_value(self.locator_adjustments),
        }

    def validate_current_provenance(self, provenance: Mapping[str, Any]) -> None:
        """Fail closed if active SUT commit or adapter contract changed after resolution."""
        actual_commit = str(provenance.get("sut_commit", ""))
        if actual_commit != self.manifest.sut_commit:
            raise MemoryStoreReuseError(
                "SUT commit changed after source resolution: "
                f"source={self.manifest.sut_commit} current={actual_commit}"
            )
        actual_adapter = str(provenance.get("adapter_contract_version", ""))
        if actual_adapter != self.manifest.adapter_contract_version:
            raise MemoryStoreReuseError(
                "SUT adapter contract changed after source resolution: "
                f"source={self.manifest.adapter_contract_version} current={actual_adapter}"
            )

    def stage_payload(self, live_measurements: Mapping[str, Any]) -> dict[str, Any]:
        """Return ingest stage payload enriched with read-only reuse evidence."""
        payload = dict(snapshot_value(self.ingest_payload))
        payload["reuse"] = {
            **snapshot_value(self.evidence),
            "live_measurements": snapshot_value(live_measurements),
        }
        return payload


@dataclass(frozen=True)
class ResolvedCanonicalHistoryStoreReuse:
    """Verified canonical history build and sealed store ready for read-only reuse."""

    source_result_root: str | Path
    source_run_id: str
    source_run_status: str
    source_history_id: str
    source_sample_id: int
    source_job_id: str
    source_build_artifact_path: str
    source_build_artifact_sha256: str
    source_history_artifact_path: str
    source_history_artifact_sha256: str
    source_add_metrics_path: str
    source_add_metrics_sha256: str
    source_add_metrics: Mapping[str, Any]
    allocation: MemoryStoreAllocation
    manifest: MemoryStoreManifest
    manifest_artifact_path: str
    manifest_file_sha256: str
    build_payload: Mapping[str, Any]
    content_hash_compatibility: str

    @property
    def memory_store_id(self) -> str:
        return self.allocation.memory_store_id

    @property
    def scope(self) -> ScopeIdentity:
        return self.allocation.scope

    def evidence(self, live_measurements: Mapping[str, Any]) -> dict[str, Any]:
        """Return canonical reuse evidence record enriched with live measurements."""
        return {
            "schema_version": 1,
            "kind": "canonical-history-reuse",
            "source_result_root": str(self.source_result_root),
            "source_run_id": self.source_run_id,
            "source_run_status": self.source_run_status,
            "source_history_id": self.source_history_id,
            "source_sample_id": self.source_sample_id,
            "source_job_id": self.source_job_id,
            "source_build_artifact_path": self.source_build_artifact_path,
            "source_build_artifact_sha256": self.source_build_artifact_sha256,
            "source_history_artifact_path": self.source_history_artifact_path,
            "source_history_artifact_sha256": self.source_history_artifact_sha256,
            "source_add_metrics_path": self.source_add_metrics_path,
            "source_add_metrics_sha256": self.source_add_metrics_sha256,
            "memory_store_id": self.memory_store_id,
            "manifest_artifact_path": self.manifest_artifact_path,
            "manifest_file_sha256": self.manifest_file_sha256,
            "content_hash_compatibility": self.content_hash_compatibility,
            "live_measurements": snapshot_value(live_measurements),
        }


def _required_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise MemoryStoreReuseError(f"source ingest {name} must be an object")
    return value


def _validate_observer(value: Any) -> Mapping[str, Any]:
    observer = _required_mapping(value, "observer")
    if observer.get("schema_version") != OBSERVER_SNAPSHOT_SCHEMA_VERSION:
        raise MemoryStoreReuseError(
            f"source observer schema_version must be {OBSERVER_SNAPSHOT_SCHEMA_VERSION}"
        )
    extractions = observer.get("extractions")
    retrievals = observer.get("retrievals")
    stages = observer.get("stages")
    arrays_valid = (
        isinstance(extractions, list) and isinstance(retrievals, list) and isinstance(stages, list)
    )
    if not arrays_valid:
        raise MemoryStoreReuseError(
            "source observer extractions, retrievals, and stages must be arrays"
        )
    if observer.get("extraction_count") != len(extractions):
        raise MemoryStoreReuseError("source observer extraction_count is inconsistent")
    if observer.get("retrieval_count") != len(retrievals):
        raise MemoryStoreReuseError("source observer retrieval_count is inconsistent")
    if observer.get("stage_count") != len(stages):
        raise MemoryStoreReuseError("source observer stage_count is inconsistent")
    return observer


def persisted_unit_content(unit: Mapping[str, Any]) -> str:
    """Return canonical unit content from the current or legacy snapshot shape."""
    direct = unit.get("content")
    if isinstance(direct, str) and direct:
        return direct
    segments = unit.get("segments")
    if isinstance(segments, list) and segments:
        contents: list[str] = []
        for segment in segments:
            if not isinstance(segment, Mapping):
                raise MemoryStoreReuseError("source persisted unit segment must be an object")
            content = segment.get("content")
            if not isinstance(content, str):
                raise MemoryStoreReuseError("source persisted unit segment content is missing")
            contents.append(content)
        return "\n".join(contents)
    if isinstance(direct, str):
        return direct
    raise MemoryStoreReuseError("source persisted unit content is missing")


def _extract_persisted_units(
    mapping: Mapping[str, Any],
) -> tuple[list[str], list[str], bool]:
    persisted = mapping.get("persisted_units")
    if not isinstance(persisted, list):
        raise MemoryStoreReuseError("source ingest persisted_units must be an array")
    unit_ids: list[str] = []
    unit_contents: list[str] = []
    legacy_unit_shapes = True
    for item in persisted:
        if not isinstance(item, Mapping):
            raise MemoryStoreReuseError("source persisted unit must be an object")
        unit_id = item.get("id")
        if not isinstance(unit_id, str) or not unit_id:
            raise MemoryStoreReuseError("source persisted unit id is missing")
        if "content" in item or not isinstance(item.get("segments"), list):
            legacy_unit_shapes = False
        unit_ids.append(unit_id)
        unit_contents.append(persisted_unit_content(item))
    return unit_ids, unit_contents, legacy_unit_shapes


def validate_ingest_payload(
    payload: Any,
    manifest: MemoryStoreManifest,
) -> tuple[Mapping[str, Any], str]:
    """Validate an ingest/history-build payload against its sealed manifest."""
    mapping = _required_mapping(payload, "artifact")
    key2ids = _required_mapping(mapping.get("key2ids"), "key2ids")
    for key, values in key2ids.items():
        invalid_items = not isinstance(values, list) or any(
            not isinstance(item, str) or not item for item in values
        )
        if not isinstance(key, str) or invalid_items:
            raise MemoryStoreReuseError("source ingest key2ids is malformed")
    unit_ids, unit_contents, legacy_unit_shapes = _extract_persisted_units(mapping)
    if tuple(unit_ids) != manifest.expected_unit_ids:
        raise MemoryStoreReuseError(
            "source persisted unit ids do not exactly match the sealed manifest"
        )
    if manifest_content_sha256(unit_contents) == manifest.content_sha256:
        content_hash_compatibility = "canonical"
    elif legacy_unit_shapes and manifest.content_sha256 == manifest_content_sha256(
        [""] * len(unit_contents)
    ):
        content_hash_compatibility = "legacy-segmented-empty-hash"
    else:
        raise MemoryStoreReuseError(
            "source persisted unit contents do not match the sealed manifest"
        )
    _validate_observer(mapping.get("observer"))
    provenance = _required_mapping(mapping.get("provenance"), "provenance")
    if provenance.get("sut_commit") != manifest.sut_commit:
        raise MemoryStoreReuseError("source ingest provenance does not match the sealed SUT commit")
    if provenance.get("adapter_contract_version") != manifest.adapter_contract_version:
        raise MemoryStoreReuseError(
            "source ingest provenance does not match the sealed adapter contract"
        )
    return mapping, content_hash_compatibility


def manifest_file_sha256(path: Path) -> str:
    """Hash a sealed manifest or source artifact file, raising ``MemoryStoreReuseError``."""
    try:
        return sha256_file(path)
    except OSError as exc:
        raise MemoryStoreReuseError(f"cannot read source sealed manifest: {path}: {exc}") from exc


def effective_reuse_allocation(
    allocation: MemoryStoreAllocation,
    manifest: MemoryStoreManifest,
) -> tuple[MemoryStoreAllocation, Mapping[str, Any]]:
    """Allow live ES endpoint override only when sealed ES measurement recorded an error."""
    es_errored = (
        manifest.status() == MemoryStoreStatus.INCOMPLETE
        and manifest.measurements.elasticsearch.status == MeasurementStatus.ERROR
    )
    if not es_errored:
        return allocation, {}
    configured_endpoint = os.getenv("ES_URL", "").strip()
    if not configured_endpoint:
        return allocation, {}
    endpoint = sanitize_backend_url(configured_endpoint)
    if endpoint == allocation.elasticsearch.endpoint_identity:
        return allocation, {}
    adjusted = replace(
        allocation,
        elasticsearch=replace(allocation.elasticsearch, endpoint_identity=endpoint),
    )
    adjustment = {
        "elasticsearch": {
            "from": allocation.elasticsearch.endpoint_identity,
            "to": endpoint,
            "reason": "sealed measurement failed; reuse requires live verification",
        }
    }
    return adjusted, adjustment


def read_required_json(path: Path, label: str) -> Mapping[str, Any]:
    """Read a required JSON object file or raise ``MemoryStoreReuseError``."""
    if not path.is_file():
        raise MemoryStoreReuseError(f"source {label} is missing: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MemoryStoreReuseError(f"source {label} is invalid: {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise MemoryStoreReuseError(f"source {label} must be a JSON object: {path}")
    return payload


__all__ = [
    "READONLY_REUSE_PURPOSE",
    "CanonicalHistoryReuseQuery",
    "MemoryStoreReuseError",
    "MemoryStoreReuseRequest",
    "ResolvedCanonicalHistoryStoreReuse",
    "ResolvedMemoryStoreReuse",
    "ReuseRecordContext",
    "effective_reuse_allocation",
    "manifest_file_sha256",
    "memory_store_reuse_request",
    "persisted_unit_content",
    "read_required_json",
    "validate_ingest_payload",
]
