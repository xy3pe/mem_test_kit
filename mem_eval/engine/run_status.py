"""RunStore projections for operational status and completed sample export."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_bytes
from mem_eval.common.contracts.specs import StageState, StageStatus
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore, TaskRecord


class SampleNotComplete(RuntimeError):
    """A sample has no valid sample.finalize checkpoint and succeeded task."""


class SampleBlocked(RuntimeError):
    """A sample has a content-policy blocked task and must not be retried."""


class SamplePendingVerification(RuntimeError):
    """A completed sample is waiting for shell-side artifact validation."""

    def __init__(self, sample_attempt: int, stage_execution_id: str) -> None:
        super().__init__(f"sample attempt {sample_attempt} is pending verification")
        self.sample_attempt = sample_attempt
        self.stage_execution_id = stage_execution_id


@dataclass(frozen=True)
class SampleAttemptRef:
    """Identifier of one formal sample attempt within a run."""

    run_id: str
    sample_id: int
    sample_attempt: int


@dataclass(frozen=True)
class CompletedSample:
    """Validated ``sample.finalize`` checkpoint payload for one sample attempt."""

    sample_id: int
    sample_attempt: int
    stage_execution_id: str
    task_id: str
    payload: Mapping[str, Any]


def _task_statuses(store: RunStore, run_id: str) -> dict[str, int]:
    return dict(Counter(task.status for task in store.list_tasks(run_id)))


def _stage_statuses(store: RunStore, run_id: str) -> dict[str, int]:
    return dict(Counter(state.status.value for state in store.list_stage_states(run_id)))


def run_status(
    store: RunStore,
    run_id: str,
    sample_id: int | None = None,
) -> dict[str, Any]:
    """Return an operational status snapshot for a run or single sample."""
    run = store.get_run(run_id)
    tasks = [
        task
        for task in store.list_tasks(run_id)
        if sample_id is None or task.sample_id == sample_id
    ]
    completed = [
        {
            "sample_id": task.sample_id,
            "sample_attempt": task.sample_attempt,
            "task_id": task.task_id,
        }
        for task in tasks
        if task.status == "succeeded"
    ]
    return {
        "run": None if run is None else asdict(run),
        "task_statuses": _task_statuses(store, run_id),
        "stage_statuses": _stage_statuses(store, run_id),
        "completed_samples": completed,
        "tasks": [
            {
                "sample_id": task.sample_id,
                "sample_attempt": task.sample_attempt,
                "status": task.status,
                "task_id": task.task_id,
            }
            for task in tasks
        ],
    }


def _completed_tasks(
    store: RunStore,
    run_id: str,
    sample_id: int,
) -> tuple[TaskRecord, ...]:
    return tuple(
        task
        for task in store.list_tasks(run_id, "succeeded")
        if task.sample_id == sample_id and task.kind == "longmemeval.sample"
    )


def _is_finalize_stage(state: StageState, sample_id: int, sample_attempt: int) -> bool:
    matches_target = (
        state.sample_id == sample_id
        and state.sample_attempt == sample_attempt
        and state.stage_name == "sample.finalize"
    )
    if not matches_target:
        return False
    has_single_artifact = state.result is not None and len(state.result.artifacts) == 1
    return state.status == StageStatus.SUCCEEDED and has_single_artifact


def _finalize_candidate(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    task: TaskRecord,
) -> CompletedSample:
    sample_id = task.sample_id
    matches = [
        state
        for state in store.list_stage_states(run_id)
        if _is_finalize_stage(state, sample_id, task.sample_attempt)
    ]
    if len(matches) != 1:
        raise SampleNotComplete(
            f"sample {sample_id} attempt {task.sample_attempt} has no finalize checkpoint"
        )
    state = matches[0]
    if state.result is None:
        raise SampleNotComplete(f"sample {sample_id} finalize checkpoint has no result")
    payload = artifacts.read_json(state.result.artifacts[0])
    if not isinstance(payload, Mapping):
        raise SampleNotComplete("sample.finalize artifact must be a JSON object")
    return CompletedSample(
        sample_id=sample_id,
        sample_attempt=task.sample_attempt,
        stage_execution_id=state.stage_execution_id,
        task_id=task.task_id,
        payload=payload,
    )


def find_completed_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
) -> CompletedSample:
    """Locate the latest succeeded task with a valid ``sample.finalize`` checkpoint."""
    for task in sorted(
        _completed_tasks(store, run_id, sample_id),
        key=lambda item: item.sample_attempt,
        reverse=True,
    ):
        try:
            return _finalize_candidate(store, artifacts, run_id, task)
        except SampleNotComplete:
            continue
    raise SampleNotComplete(
        f"sample {sample_id} has no succeeded task with a valid finalize checkpoint"
    )


def find_pending_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
) -> CompletedSample:
    """Locate the latest ``pending_verification`` sample with a finalize checkpoint."""
    tasks = [
        task
        for task in store.list_tasks(run_id, "pending_verification")
        if task.sample_id == sample_id and task.kind == "longmemeval.sample"
    ]
    for task in sorted(tasks, key=lambda item: item.sample_attempt, reverse=True):
        try:
            return _finalize_candidate(store, artifacts, run_id, task)
        except SampleNotComplete:
            continue
    raise SampleNotComplete(f"sample {sample_id} has no pending verified checkpoint")


def find_blocked_sample(store: RunStore, run_id: str, sample_id: int) -> bool:
    """Return True when the sample has a content-policy blocked task."""
    return any(
        task.sample_id == sample_id
        and task.kind == "longmemeval.sample"
        and task.status == "blocked"
        for task in store.list_tasks(run_id)
    )


def export_completed_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
    output_dir: str | Path,
) -> CompletedSample:
    """Export one completed sample projection or raise pending/blocked/incomplete."""
    try:
        completed = find_completed_sample(store, artifacts, run_id, sample_id)
    except SampleNotComplete:
        try:
            pending = find_pending_sample(store, artifacts, run_id, sample_id)
        except SampleNotComplete:
            if find_blocked_sample(store, run_id, sample_id):
                raise SampleBlocked(f"sample {sample_id} is blocked") from None
            raise
        raise SamplePendingVerification(
            pending.sample_attempt, pending.stage_execution_id
        ) from None
    _write_completed_projection(completed, output_dir)
    return completed


def _matches_sample_attempt(task: TaskRecord, sample_id: int, sample_attempt: int) -> bool:
    return (
        task.sample_id == sample_id
        and task.sample_attempt == sample_attempt
        and task.kind == "longmemeval.sample"
    )


def prepare_completed_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
    sample_attempt: int,
) -> CompletedSample:
    """Validate that one sample attempt is ready to be accepted into the run."""
    tasks = [
        task
        for task in store.list_tasks(run_id)
        if _matches_sample_attempt(task, sample_id, sample_attempt)
    ]
    if len(tasks) != 1:
        raise SampleNotComplete(
            f"expected one sample task for {sample_id} attempt {sample_attempt}"
        )
    if tasks[0].status not in {"pending_verification", "succeeded"}:
        raise SampleNotComplete(f"sample task is not ready for acceptance: {tasks[0].status}")
    return _finalize_candidate(store, artifacts, run_id, tasks[0])


def accept_completed_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    sample: SampleAttemptRef,
    output_dir: str | Path,
) -> CompletedSample:
    """Publish a verified sample projection and transition its task to ``succeeded``."""
    completed = prepare_completed_sample(
        store,
        artifacts,
        sample.run_id,
        sample.sample_id,
        sample.sample_attempt,
    )
    publish_completed_sample(completed, output_dir)
    store.set_task_status(completed.task_id, "succeeded")
    return completed


def publish_completed_sample(completed: CompletedSample, output_dir: str | Path) -> None:
    """Atomically write result projection files for an already validated sample."""
    _write_completed_projection(completed, output_dir)


def verify_completed_run(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    expected_sample_ids: tuple[int, ...],
) -> dict[str, Any]:
    """Verify every expected sample has a succeeded task and valid finalize artifact."""
    expected = tuple(sorted(set(expected_sample_ids)))
    completed: list[int] = []
    missing: list[dict[str, Any]] = []
    for sample_id in expected:
        try:
            find_completed_sample(store, artifacts, run_id, sample_id)
        except SampleNotComplete as exc:
            missing.append({"sample_id": sample_id, "reason": str(exc)})
        else:
            completed.append(sample_id)
    task_statuses = _task_statuses(store, run_id)
    return {
        "run_id": run_id,
        "ok": len(completed) == len(expected),
        "expected": len(expected),
        "completed": len(completed),
        "completed_sample_ids": completed,
        "missing": missing,
        "task_statuses": task_statuses,
    }


def _write_completed_projection(completed: CompletedSample, output_dir: str | Path) -> None:
    output = Path(output_dir)
    result_bytes = (json.dumps(completed.payload, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8"
    )
    atomic_write_bytes(output / "result.json", result_bytes)
    atomic_write_bytes(
        output / "canonical_attempt.txt",
        f"{completed.sample_attempt}\n".encode("ascii"),
    )
    # COMPLETE is a projection of the RunStore checkpoint, never a resume input.
    atomic_write_bytes(output / "COMPLETE", b"")
    (output / "FAILED").unlink(missing_ok=True)


__all__ = [
    "CompletedSample",
    "SampleAttemptRef",
    "SampleBlocked",
    "SampleNotComplete",
    "SamplePendingVerification",
    "accept_completed_sample",
    "export_completed_sample",
    "find_blocked_sample",
    "find_completed_sample",
    "find_pending_sample",
    "prepare_completed_sample",
    "publish_completed_sample",
    "run_status",
    "verify_completed_run",
]
