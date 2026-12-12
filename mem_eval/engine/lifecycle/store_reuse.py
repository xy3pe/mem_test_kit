"""Fail-closed reuse resolution and live verification of retained SUT memory stores."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass, replace
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.memory_store import (
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreStatus,
    ScopeIdentity,
)
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.contracts.specs import StageStatus
from mem_eval.engine.lifecycle.store_lifecycle import (
    MemoryStoreLifecycle,
    MemoryStoreRecord,
    allocation_from_mapping,
)
from mem_eval.engine.lifecycle.store_reuse_match import (
    READONLY_REUSE_PURPOSE,
    CanonicalHistoryReuseQuery,
    MemoryStoreReuseError,
    MemoryStoreReuseRequest,
    ResolvedCanonicalHistoryStoreReuse,
    ResolvedMemoryStoreReuse,
    ReuseRecordContext,
    effective_reuse_allocation,
    manifest_file_sha256,
    read_required_json,
    validate_ingest_payload,
)
from mem_eval.engine.stage_graph import make_stage_execution_id
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJob, EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.memory_store_inventory import measure_memory_store
from mem_eval.sut.observer import snapshot_value


def _validate_canonical_query(query: CanonicalHistoryReuseQuery) -> Path:
    if not query.source_run_id:
        raise MemoryStoreReuseError("source run id is required")
    if not query.history_id:
        raise MemoryStoreReuseError("source history id is required")
    if not query.expected_history_sha256:
        raise MemoryStoreReuseError("expected history sha256 is required")
    if not query.sut_commit:
        raise MemoryStoreReuseError("current SUT commit is required")
    return Path(query.source_result_root).expanduser().resolve()


def _load_canonical_history_job(
    source_store: RunStore,
    query: CanonicalHistoryReuseQuery,
) -> EvaluationJob:
    succeeded = EvaluationJobStore(source_store, read_only=True).list_jobs(
        query.source_run_id, "succeeded"
    )
    jobs = [
        job
        for job in succeeded
        if job.kind == "history_build" and job.history_id == query.history_id
    ]
    if len(jobs) != 1:
        raise MemoryStoreReuseError(
            f"source history {query.history_id} must have exactly one successful build"
        )
    source_job = jobs[0]
    if source_job.payload_sha256 != query.expected_history_sha256:
        raise MemoryStoreReuseError(
            "source history input differs from the requested canonical history"
        )
    return source_job


def _load_canonical_history_artifacts(
    artifact_root: Path,
    query: CanonicalHistoryReuseQuery,
) -> tuple[int, Path, str, Path, Mapping[str, Any]]:
    selection = read_required_json(
        artifact_root / "canonical/selection.json",
        "canonical selection index",
    )
    sample_ids = selection.get("history_sample_ids")
    if not isinstance(sample_ids, Mapping) or query.history_id not in sample_ids:
        raise MemoryStoreReuseError(
            f"source selection has no sample id for history {query.history_id}"
        )
    source_sample_id = int(sample_ids[query.history_id])
    digest = canonical_sha256({"schema_version": 1, "history_id": query.history_id})

    history_path = artifact_root / "canonical/histories" / f"{digest}.json"
    history_payload = read_required_json(history_path, "canonical history artifact")
    history_object = history_payload.get("history")
    if not isinstance(history_object, Mapping) or history_object.get("history_id") != (
        query.history_id
    ):
        raise MemoryStoreReuseError("source canonical history artifact identity is inconsistent")
    if int(history_payload.get("sample_id", -1)) != source_sample_id:
        raise MemoryStoreReuseError("source canonical history sample id is inconsistent")
    if canonical_sha256(history_object) != query.expected_history_sha256:
        raise MemoryStoreReuseError(
            "source canonical history artifact content differs from the job"
        )

    build_relpath = f"canonical/history-builds/{digest}.json"
    build_path = artifact_root / build_relpath
    build_payload = read_required_json(build_path, "canonical history build artifact")
    if build_payload.get("history_id") != query.history_id:
        raise MemoryStoreReuseError("source history build artifact identity is inconsistent")
    if int(build_payload.get("sample_id", -1)) != source_sample_id:
        raise MemoryStoreReuseError("source history build sample id is inconsistent")
    if build_payload.get("add_infer") is not True:
        raise MemoryStoreReuseError("source history build was not produced with infer=true")
    return source_sample_id, history_path, build_relpath, build_path, build_payload


def _load_single_sealed_record(
    lifecycle: MemoryStoreLifecycle,
    run_id: str,
    sample_id: int,
    sample_attempt: int,
    label: str,
) -> MemoryStoreRecord:
    target_key = (sample_id, sample_attempt)
    records = [
        record
        for record in lifecycle.list_records(run_id)
        if (record.allocation.sample_id, record.allocation.sample_attempt) == target_key
    ]
    if len(records) != 1:
        raise MemoryStoreReuseError(f"{label} must have exactly one sealed store")
    return records[0]


def resolve_canonical_history_store_reuse(
    query: CanonicalHistoryReuseQuery,
) -> ResolvedCanonicalHistoryStoreReuse:
    """Resolve one successful canonical history build for read-only reuse."""
    root = _validate_canonical_query(query)
    database_path = root / "run-store.sqlite3"
    artifact_root = root / "artifacts"
    source_store = RunStore(database_path, read_only=True)
    source_artifacts = ArtifactStore(artifact_root)
    source_run = source_store.get_run(query.source_run_id)
    if source_run is None:
        raise MemoryStoreReuseError(f"source run does not exist: {query.source_run_id}")
    if source_run.status not in {"completed", "failed"}:
        raise MemoryStoreReuseError(
            f"source run must be terminal completed or failed, got {source_run.status}"
        )

    source_job = _load_canonical_history_job(source_store, query)
    (
        source_sample_id,
        history_path,
        build_relpath,
        build_path,
        build_payload,
    ) = _load_canonical_history_artifacts(artifact_root, query)

    lifecycle = MemoryStoreLifecycle(source_store, source_artifacts)
    record = _load_single_sealed_record(
        lifecycle,
        query.source_run_id,
        source_sample_id,
        1,
        f"source history {query.history_id}",
    )
    if record.manifest is None:
        raise MemoryStoreReuseError(
            f"source memory store is not sealed: {record.allocation.memory_store_id}"
        )
    if snapshot_value(record.allocation) != build_payload.get("allocation"):
        raise MemoryStoreReuseError(
            "source build allocation differs from the sealed store allocation"
        )
    manifest = record.manifest
    if manifest.sut_commit != query.sut_commit:
        raise MemoryStoreReuseError(
            f"source and treatment SUT commit differ: "
            f"source={manifest.sut_commit} current={query.sut_commit}"
        )
    if build_payload.get("manifest_sha256") != canonical_sha256(manifest):
        raise MemoryStoreReuseError("source build manifest hash differs from the sealed manifest")
    _, content_hash_compatibility = validate_ingest_payload(build_payload, manifest)

    add_metrics_path = (
        root / "experiment/canonical-worker/history_build" / source_job.job_id / "add_metrics.json"
    )
    add_metrics = read_required_json(add_metrics_path, "history add metrics")
    if add_metrics.get("history_id") != query.history_id or add_metrics.get("status") != (
        "completed"
    ):
        raise MemoryStoreReuseError(
            "source history add metrics are incomplete or have the wrong identity"
        )

    manifest_path = artifact_root / record.manifest_artifact_path
    return ResolvedCanonicalHistoryStoreReuse(
        source_result_root=root,
        source_run_id=query.source_run_id,
        source_run_status=source_run.status,
        source_history_id=query.history_id,
        source_sample_id=source_sample_id,
        source_job_id=source_job.job_id,
        source_build_artifact_path=build_relpath,
        source_build_artifact_sha256=manifest_file_sha256(build_path),
        source_history_artifact_path=str(history_path.relative_to(artifact_root)),
        source_history_artifact_sha256=manifest_file_sha256(history_path),
        source_add_metrics_path=str(add_metrics_path),
        source_add_metrics_sha256=manifest_file_sha256(add_metrics_path),
        source_add_metrics=add_metrics,
        allocation=allocation_from_mapping(build_payload["allocation"]),
        manifest=manifest,
        manifest_artifact_path=record.manifest_artifact_path,
        manifest_file_sha256=manifest_file_sha256(manifest_path),
        build_payload=build_payload,
        content_hash_compatibility=content_hash_compatibility,
    )


def _is_succeeded_ingest_state(state: Any, sample_id: int, source_attempt: int) -> bool:
    matches_target = (
        state.sample_id == sample_id
        and state.sample_attempt == source_attempt
        and state.stage_name == "sample.ingest"
    )
    return matches_target and state.status == StageStatus.SUCCEEDED


def _load_sample_ingest_state(
    source_store: RunStore,
    source_artifacts: ArtifactStore,
    request: MemoryStoreReuseRequest,
    sample_id: int,
) -> tuple[Any, Any, Any, Any]:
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
        if _is_succeeded_ingest_state(state, sample_id, source_attempt)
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
    if ingest_state.result is None or len(ingest_state.result.artifacts) != 1:
        raise MemoryStoreReuseError("source sample.ingest must contain exactly one artifact")
    source_artifact = ingest_state.result.artifacts[0]
    try:
        ingest_payload = source_artifacts.read_json(source_artifact)
    except Exception as exc:
        raise MemoryStoreReuseError(f"source sample.ingest artifact is invalid: {exc}") from exc
    return source_task, ingest_state, source_artifact, ingest_payload


def resolve_memory_store_reuse(
    request: MemoryStoreReuseRequest,
    *,
    sample_id: int,
    sut_commit: str,
) -> ResolvedMemoryStoreReuse:
    """Resolve one successful sample store from a terminal source run for read-only reuse."""
    if not isinstance(request, MemoryStoreReuseRequest):
        raise TypeError("request must be MemoryStoreReuseRequest")
    if not isinstance(sut_commit, str) or not sut_commit:
        raise MemoryStoreReuseError("current SUT commit is required for store reuse")
    root = Path(request.result_root)
    database_path = root / "runtime" / "run_store.sqlite3"
    artifact_root = root / "artifacts"
    if not database_path.is_file():
        raise MemoryStoreReuseError(f"source RunStore is missing: {database_path}")
    if not artifact_root.is_dir():
        raise MemoryStoreReuseError(f"source artifact root is missing: {artifact_root}")

    source_store = RunStore(database_path, read_only=True)
    source_artifacts = ArtifactStore(artifact_root)
    source_run = source_store.get_run(request.source_run_id)
    if source_run is None:
        raise MemoryStoreReuseError(f"source run does not exist: {request.source_run_id}")
    if source_run.status not in {"completed", "failed"}:
        raise MemoryStoreReuseError(
            f"source run must be terminal completed or failed, got {source_run.status}"
        )

    source_task, ingest_state, source_artifact, ingest_payload = _load_sample_ingest_state(
        source_store, source_artifacts, request, sample_id
    )
    source_attempt = source_task.sample_attempt

    lifecycle = MemoryStoreLifecycle(source_store, source_artifacts)
    record = _load_single_sealed_record(
        lifecycle,
        request.source_run_id,
        sample_id,
        source_attempt,
        f"source sample {sample_id}",
    )
    unusable_statuses = {MemoryStoreStatus.EMPTY, MemoryStoreStatus.MISSING}
    if record.manifest is None or record.manifest.status() in unusable_statuses:
        status_text = record.manifest.status().value if record.manifest else "missing"
        raise MemoryStoreReuseError(
            f"source memory store is not reusable: {record.allocation.memory_store_id} "
            f"status={status_text}"
        )
    manifest = record.manifest
    if manifest.sut_commit != sut_commit:
        raise MemoryStoreReuseError(
            f"source and treatment SUT commit differ: "
            f"source={manifest.sut_commit} current={sut_commit}"
        )
    identity_matches = (
        manifest.allocation.run_id == request.source_run_id
        and manifest.allocation.sample_id == sample_id
        and manifest.allocation.sample_attempt == source_attempt
    )
    if not identity_matches:
        raise MemoryStoreReuseError("sealed manifest identity does not match the source task")

    payload, content_hash_compatibility = validate_ingest_payload(ingest_payload, manifest)
    manifest_path = source_artifacts.root / record.manifest_artifact_path
    effective_allocation, locator_adjustments = effective_reuse_allocation(
        record.allocation, manifest
    )
    return ResolvedMemoryStoreReuse(
        request=request,
        allocation=effective_allocation,
        source_allocation=record.allocation,
        manifest=manifest,
        locator_adjustments=locator_adjustments,
        manifest_artifact_path=record.manifest_artifact_path,
        manifest_sha256=manifest_file_sha256(manifest_path),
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
    """Copy scope identity fields onto a dataclass SUT query scope template."""
    if not is_dataclass(template_scope) or isinstance(template_scope, type):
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


def verify_memory_store_allocation(
    allocation: MemoryStoreAllocation,
    backend_factory: Callable[[MemoryStoreAllocation], Any],
) -> Mapping[str, Any]:
    """Verify Redis, Elasticsearch, and Milvus all report non-empty live measurements."""
    with backend_factory(allocation) as backends:
        measurements = measure_memory_store(
            allocation,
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
            raise MemoryStoreReuseError(f"{label} live store measurement is empty")
    return snapshot_value(measurements)


def verify_live_memory_store(
    reuse: ResolvedMemoryStoreReuse,
    backend_factory: Callable[[MemoryStoreAllocation], Any],
) -> Mapping[str, Any]:
    """Verify the live backends for a resolved sample memory store reuse."""
    return verify_memory_store_allocation(reuse.allocation, backend_factory)


def write_reuse_record(
    path: str | Path,
    reuse: ResolvedMemoryStoreReuse,
    context: ReuseRecordContext,
) -> None:
    """Atomically write a read-only reuse audit record for one sample attempt."""
    payload = {
        "schema_version": 1,
        "kind": "readonly_reuse",
        "run_id": context.run_id,
        "sample_id": context.sample_id,
        "sample_attempt": context.sample_attempt,
        "source": snapshot_value(reuse.evidence),
        "live_measurements": snapshot_value(context.live_measurements),
        "reference": {
            "run_id": context.run_id,
            "purpose": READONLY_REUSE_PURPOSE,
            "active_during_sample": True,
        },
    }
    atomic_write_json(path, snapshot_value(payload))


__all__ = [
    "resolve_canonical_history_store_reuse",
    "resolve_memory_store_reuse",
    "restore_source_scope",
    "verify_live_memory_store",
    "verify_memory_store_allocation",
    "write_reuse_record",
]
