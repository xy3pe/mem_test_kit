"""Fail-closed reuse of successful samples from a terminal run."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, fields, is_dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from ..contracts.memory_store import (
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreManifest,
    MemoryStoreStatus,
    ScopeIdentity,
    manifest_content_sha256,
    sanitize_backend_url,
)
from ..contracts.specs import ArtifactRef, StageStatus
from ..storage.artifact_store import ArtifactStore
from ..storage.run_store import RunStore
from ..sut.memory_store_inventory import measure_memory_store
from ..sut.observer import snapshot_value
from .memory_store_lifecycle import MemoryStoreLifecycle
from .stage_graph import make_stage_execution_id

READONLY_REUSE_PURPOSE = "readonly-reuse"


class MemoryStoreReuseError(RuntimeError):
    """A source store cannot be reused without changing evaluation semantics."""


@dataclass(frozen=True)
class MemoryStoreReuseRequest:
    result_root: str | Path
    source_run_id: str

    def __post_init__(self) -> None:
        root = Path(self.result_root).expanduser().resolve()
        if not isinstance(self.source_run_id, str) or not self.source_run_id.strip():
            raise MemoryStoreReuseError("source run id must be a non-empty string")
        object.__setattr__(self, "result_root", root)
        object.__setattr__(self, "source_run_id", self.source_run_id.strip())


def memory_store_reuse_request(
    result_root: str | None, source_run_id: str | None
) -> MemoryStoreReuseRequest | None:
    result = (result_root or "").strip()
    run_id = (source_run_id or "").strip()
    if bool(result) != bool(run_id):
        raise ValueError(
            "memory store reuse result and run id must be provided together"
        )
    return MemoryStoreReuseRequest(result, run_id) if result else None


@dataclass(frozen=True)
class ResolvedMemoryStoreReuse:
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
            "source_adapter_contract_version": (
                self.manifest.adapter_contract_version
            ),
            "source_allocation": snapshot_value(self.source_allocation),
            "source_manifest_allocation": snapshot_value(self.manifest.allocation),
            "effective_allocation": snapshot_value(self.allocation),
            "locator_adjustments": snapshot_value(self.locator_adjustments),
        }

    def validate_current_provenance(self, provenance: Mapping[str, Any]) -> None:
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
        payload = dict(snapshot_value(self.ingest_payload))
        payload["reuse"] = {
            **snapshot_value(self.evidence),
            "live_measurements": snapshot_value(live_measurements),
        }
        return payload


def _required_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise MemoryStoreReuseError(f"source ingest {name} must be an object")
    return value


def _validate_observer(value: Any) -> Mapping[str, Any]:
    observer = _required_mapping(value, "observer")
    if observer.get("schema_version") != 1:
        raise MemoryStoreReuseError("source observer schema_version must be 1")
    extractions = observer.get("extractions")
    retrievals = observer.get("retrievals")
    if not isinstance(extractions, list) or not isinstance(retrievals, list):
        raise MemoryStoreReuseError(
            "source observer extractions and retrievals must be arrays"
        )
    if observer.get("extraction_count") != len(extractions):
        raise MemoryStoreReuseError("source observer extraction_count is inconsistent")
    if observer.get("retrieval_count") != len(retrievals):
        raise MemoryStoreReuseError("source observer retrieval_count is inconsistent")
    return observer


def persisted_unit_content(unit: Mapping[str, Any]) -> str:
    """Return canonical unit content from the current or legacy snapshot shape."""
    direct = unit.get("content")
    if isinstance(direct, str) and direct:
        return direct
    segments = unit.get("segments")
    if isinstance(segments, list) and segments:
        contents = []
        for segment in segments:
            if not isinstance(segment, Mapping):
                raise MemoryStoreReuseError(
                    "source persisted unit segment must be an object"
                )
            content = segment.get("content")
            if not isinstance(content, str):
                raise MemoryStoreReuseError(
                    "source persisted unit segment content is missing"
                )
            contents.append(content)
        return "\n".join(contents)
    if isinstance(direct, str):
        return direct
    raise MemoryStoreReuseError("source persisted unit content is missing")


def _validate_ingest_payload(
    payload: Any,
    manifest: MemoryStoreManifest,
) -> tuple[Mapping[str, Any], str]:
    mapping = _required_mapping(payload, "artifact")
    key2ids = _required_mapping(mapping.get("key2ids"), "key2ids")
    for key, values in key2ids.items():
        if not isinstance(key, str) or not isinstance(values, list) or any(
            not isinstance(item, str) or not item for item in values
        ):
            raise MemoryStoreReuseError("source ingest key2ids is malformed")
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
        raise MemoryStoreReuseError(
            "source ingest provenance does not match the sealed SUT commit"
        )
    if (
        provenance.get("adapter_contract_version")
        != manifest.adapter_contract_version
    ):
        raise MemoryStoreReuseError(
            "source ingest provenance does not match the sealed adapter contract"
        )
    return mapping, content_hash_compatibility


def _manifest_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise MemoryStoreReuseError(
            f"cannot read source sealed manifest: {path}: {exc}"
        ) from exc


def _effective_reuse_allocation(
    allocation: MemoryStoreAllocation,
    manifest: MemoryStoreManifest,
) -> tuple[MemoryStoreAllocation, Mapping[str, Any]]:
    if (
        manifest.status() != MemoryStoreStatus.INCOMPLETE
        or manifest.measurements.elasticsearch.status != MeasurementStatus.ERROR
    ):
        return allocation, {}
    configured_endpoint = os.getenv("ES_URL", "").strip()
    if not configured_endpoint:
        return allocation, {}
    endpoint = sanitize_backend_url(configured_endpoint)
    if endpoint == allocation.elasticsearch.endpoint_identity:
        return allocation, {}
    adjusted = replace(
        allocation,
        elasticsearch=replace(
            allocation.elasticsearch,
            endpoint_identity=endpoint,
        ),
    )
    adjustment = {
        "elasticsearch": {
            "from": allocation.elasticsearch.endpoint_identity,
            "to": endpoint,
            "reason": "sealed measurement failed; reuse requires live verification",
        }
    }
    return adjusted, adjustment


def resolve_memory_store_reuse(
    request: MemoryStoreReuseRequest,
    *,
    sample_id: int,
    sut_commit: str,
) -> ResolvedMemoryStoreReuse:
    if not isinstance(request, MemoryStoreReuseRequest):
        raise TypeError("request must be MemoryStoreReuseRequest")
    if not isinstance(sut_commit, str) or not sut_commit:
        raise MemoryStoreReuseError("current SUT commit is required for store reuse")
    database_path = request.result_root / "runtime" / "run_store.sqlite3"
    artifact_root = request.result_root / "artifacts"
    if not database_path.is_file():
        raise MemoryStoreReuseError(f"source RunStore is missing: {database_path}")
    if not artifact_root.is_dir():
        raise MemoryStoreReuseError(f"source artifact root is missing: {artifact_root}")

    source_store = RunStore(database_path, read_only=True)
    source_artifacts = ArtifactStore(artifact_root)
    source_run = source_store.get_run(request.source_run_id)
    if source_run is None:
        raise MemoryStoreReuseError(
            f"source run does not exist: {request.source_run_id}"
        )
    if source_run.status not in {"completed", "failed"}:
        raise MemoryStoreReuseError(
            f"source run must be terminal completed or failed, got {source_run.status}"
        )

    succeeded_tasks = [
        task
        for task in source_store.list_tasks(request.source_run_id, "succeeded")
        if task.sample_id == sample_id and task.kind == "longmemeval.sample"
    ]
    if len(succeeded_tasks) != 1:
        raise MemoryStoreReuseError(
            f"source sample {sample_id} must have exactly one succeeded task"
        )
    source_task = succeeded_tasks[0]
    source_attempt = source_task.sample_attempt
    stage_execution_id = make_stage_execution_id(
        request.source_run_id,
        sample_id,
        source_attempt,
        "sample.ingest",
    )

    ingest_states = [
        state
        for state in source_store.list_stage_states(request.source_run_id)
        if state.sample_id == sample_id
        and state.sample_attempt == source_attempt
        and state.stage_name == "sample.ingest"
        and state.status == StageStatus.SUCCEEDED
    ]
    if len(ingest_states) != 1:
        raise MemoryStoreReuseError(
            f"source sample {sample_id} must have exactly one successful sample.ingest"
        )
    ingest_state = ingest_states[0]
    if ingest_state.stage_execution_id != stage_execution_id:
        raise MemoryStoreReuseError(
            "source sample.ingest execution id does not match the current Stage identity"
        )
    if (
        ingest_state.result is None
        or len(ingest_state.result.artifacts) != 1
    ):
        raise MemoryStoreReuseError(
            "source sample.ingest must contain exactly one artifact"
        )
    source_artifact = ingest_state.result.artifacts[0]
    try:
        ingest_payload = source_artifacts.read_json(source_artifact)
    except Exception as exc:
        raise MemoryStoreReuseError(
            f"source sample.ingest artifact is invalid: {exc}"
        ) from exc

    lifecycle = MemoryStoreLifecycle(source_store, source_artifacts)
    store_records = [
        record
        for record in lifecycle.list_records(request.source_run_id)
        if record.allocation.sample_id == sample_id
        and record.allocation.sample_attempt == source_attempt
    ]
    if len(store_records) != 1:
        raise MemoryStoreReuseError(
            f"source sample {sample_id} must have exactly one sealed memory store"
        )
    record = store_records[0]
    if record.manifest is None or record.manifest.status() in {
        MemoryStoreStatus.EMPTY,
        MemoryStoreStatus.MISSING,
    }:
        raise MemoryStoreReuseError(
            f"source memory store is not reusable: {record.allocation.memory_store_id} "
            f"status={record.manifest.status().value if record.manifest else 'missing'}"
        )
    manifest = record.manifest
    if manifest.sut_commit != sut_commit:
        raise MemoryStoreReuseError(
            "source and treatment SUT commit differ: "
            f"source={manifest.sut_commit} current={sut_commit}"
        )
    if (
        manifest.allocation.run_id != request.source_run_id
        or manifest.allocation.sample_id != sample_id
        or manifest.allocation.sample_attempt != source_attempt
    ):
        raise MemoryStoreReuseError(
            "sealed manifest identity does not match the source task"
        )
    payload, content_hash_compatibility = _validate_ingest_payload(
        ingest_payload, manifest
    )
    manifest_path = source_artifacts.root / record.manifest_artifact_path
    effective_allocation, locator_adjustments = _effective_reuse_allocation(
        record.allocation, manifest
    )
    return ResolvedMemoryStoreReuse(
        request=request,
        allocation=effective_allocation,
        source_allocation=record.allocation,
        manifest=manifest,
        locator_adjustments=locator_adjustments,
        manifest_artifact_path=record.manifest_artifact_path,
        manifest_sha256=_manifest_sha256(manifest_path),
        source_sample_attempt=source_attempt,
        source_run_status=source_run.status,
        source_task_id=source_task.task_id,
        source_stage_execution_id=ingest_state.stage_execution_id,
        source_stage_input_sha256=ingest_state.input_sha256,
        source_artifact=source_artifact,
        ingest_payload=payload,
        content_hash_compatibility=content_hash_compatibility,
    )


def restore_source_scope(template_scope: Any, identity: ScopeIdentity) -> Any:
    if not is_dataclass(template_scope):
        raise MemoryStoreReuseError("SUT query scope must be a dataclass")
    values = {
        item.name: getattr(identity, item.name)
        for item in fields(template_scope)
        if hasattr(identity, item.name)
    }
    try:
        return replace(template_scope, **values)
    except TypeError as exc:
        raise MemoryStoreReuseError(f"cannot restore source SUT scope: {exc}") from exc


def verify_live_memory_store(
    reuse: ResolvedMemoryStoreReuse,
    backend_factory: Callable[[MemoryStoreAllocation], Any],
) -> Mapping[str, Any]:
    with backend_factory(reuse.allocation) as backends:
        measurements = measure_memory_store(
            reuse.allocation,
            redis_client=backends.redis_client,
            elasticsearch_client=backends.elasticsearch_client,
            milvus_client=backends.milvus_client,
        )
    for label, measurement in (
        ("Redis", measurements.redis),
        ("Elasticsearch", measurements.elasticsearch),
        ("Milvus", measurements.milvus),
    ):
        if measurement.status != MeasurementStatus.MEASURED:
            raise MemoryStoreReuseError(
                f"{label} live store measurement failed: {measurement.error}"
            )
        if not measurement.object_count:
            raise MemoryStoreReuseError(
                f"{label} live store measurement is empty"
            )
    return snapshot_value(measurements)


def write_reuse_record(
    path: str | Path,
    reuse: ResolvedMemoryStoreReuse,
    *,
    run_id: str,
    sample_id: int,
    sample_attempt: int,
    live_measurements: Mapping[str, Any],
) -> None:
    target = Path(path)
    payload = {
        "schema_version": 1,
        "kind": "readonly_reuse",
        "run_id": run_id,
        "sample_id": sample_id,
        "sample_attempt": sample_attempt,
        "source": snapshot_value(reuse.evidence),
        "live_measurements": snapshot_value(live_measurements),
        "reference": {
            "run_id": run_id,
            "purpose": READONLY_REUSE_PURPOSE,
            "active_during_sample": True,
        },
    }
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
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
