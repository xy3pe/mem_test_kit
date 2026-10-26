"""RunStore projections for operational status and completed sample export."""

from __future__ import annotations

import json
import os
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from ..contracts.specs import StageStatus
from ..storage.artifact_store import ArtifactStore
from ..storage.run_store import RunStore


class SampleNotComplete(RuntimeError):
    """A sample has no valid sample.finalize checkpoint and succeeded task."""


class SampleBlocked(RuntimeError):
    """A sample has a content-policy blocked task and must not be retried."""


class SamplePendingVerification(RuntimeError):
    """A completed sample is waiting for shell-side artifact validation."""

    def __init__(self, sample_attempt: int, stage_execution_id: str) -> None:
        super().__init__(
            f"sample attempt {sample_attempt} is pending verification"
        )
        self.sample_attempt = sample_attempt
        self.stage_execution_id = stage_execution_id


@dataclass(frozen=True)
class CompletedSample:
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
    store: RunStore, run_id: str, sample_id: int | None = None
) -> dict[str, Any]:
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
    store: RunStore, run_id: str, sample_id: int
) -> tuple[object, ...]:
    return tuple(
        task
        for task in store.list_tasks(run_id, "succeeded")
        if task.sample_id == sample_id and task.kind == "longmemeval.sample"
    )


def _finalize_candidate(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
    task,
) -> CompletedSample:
    matches = [
        state
        for state in store.list_stage_states(run_id)
        if state.sample_id == sample_id
        and state.sample_attempt == task.sample_attempt
        and state.stage_name == "sample.finalize"
        and state.status == StageStatus.SUCCEEDED
        and state.result is not None
        and len(state.result.artifacts) == 1
    ]
    if len(matches) != 1:
        raise SampleNotComplete(
            f"sample {sample_id} attempt {task.sample_attempt} has no finalize checkpoint"
        )
    state = matches[0]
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
    for task in sorted(
        _completed_tasks(store, run_id, sample_id),
        key=lambda item: item.sample_attempt,
        reverse=True,
    ):
        try:
            return _finalize_candidate(
                store, artifacts, run_id, sample_id, task
            )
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
    tasks = [
        task
        for task in store.list_tasks(run_id, "pending_verification")
        if task.sample_id == sample_id and task.kind == "longmemeval.sample"
    ]
    for task in sorted(tasks, key=lambda item: item.sample_attempt, reverse=True):
        try:
            return _finalize_candidate(store, artifacts, run_id, sample_id, task)
        except SampleNotComplete:
            continue
    raise SampleNotComplete(f"sample {sample_id} has no pending verified checkpoint")


def find_blocked_sample(store: RunStore, run_id: str, sample_id: int) -> bool:
    return any(
        task.sample_id == sample_id
        and task.kind == "longmemeval.sample"
        and task.status == "blocked"
        for task in store.list_tasks(run_id)
    )


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(raw)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def export_completed_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
    output_dir: str | Path,
) -> CompletedSample:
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


def accept_completed_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
    sample_attempt: int,
    output_dir: str | Path,
) -> CompletedSample:
    completed = prepare_completed_sample(
        store,
        artifacts,
        run_id,
        sample_id,
        sample_attempt,
    )
    publish_completed_sample(completed, output_dir)
    store.set_task_status(completed.task_id, "succeeded")
    return completed


def prepare_completed_sample(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    sample_id: int,
    sample_attempt: int,
) -> CompletedSample:
    tasks = [
        task
        for task in store.list_tasks(run_id)
        if task.sample_id == sample_id
        and task.sample_attempt == sample_attempt
        and task.kind == "longmemeval.sample"
    ]
    if len(tasks) != 1:
        raise SampleNotComplete(
            f"expected one sample task for {sample_id} attempt {sample_attempt}"
        )
    if tasks[0].status not in {"pending_verification", "succeeded"}:
        raise SampleNotComplete(
            f"sample task is not ready for acceptance: {tasks[0].status}"
        )
    return _finalize_candidate(store, artifacts, run_id, sample_id, tasks[0])


def publish_completed_sample(
    completed: CompletedSample, output_dir: str | Path
) -> None:
    _write_completed_projection(completed, output_dir)


def verify_completed_run(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    expected_sample_ids: tuple[int, ...],
) -> dict[str, Any]:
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


def _write_completed_projection(
    completed: CompletedSample, output_dir: str | Path
) -> None:
    output = Path(output_dir)
    result_bytes = (
        json.dumps(completed.payload, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    _atomic_write(output / "result.json", result_bytes)
    _atomic_write(
        output / "canonical_attempt.txt",
        f"{completed.sample_attempt}\n".encode("ascii"),
    )
    # COMPLETE is a projection of the RunStore checkpoint, never a resume input.
    _atomic_write(output / "COMPLETE", b"")
    (output / "FAILED").unlink(missing_ok=True)
