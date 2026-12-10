"""Fenced Stage execution and atomic checkpoint publication."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from mem_eval.common.contracts.events import Event, EventActor, EventContext
from mem_eval.common.contracts.specs import (
    ArtifactRef,
    Lease,
    StageResult,
    StageState,
    StageStatus,
)
from mem_eval.engine.stage_graph import StageGraph, StageNode
from mem_eval.storage.artifact_store import ArtifactIntegrityError, ArtifactStore
from mem_eval.storage.run_store import RunStore

StageHandler = Callable[[], Any]


class StageExecutionError(RuntimeError):
    """A Stage could not be executed consistently."""


class StageCorruption(StageExecutionError):
    """A completed Stage points at a missing or invalid artifact."""


@dataclass(frozen=True)
class StageExecutionRequest:
    """Target stage identity, input digest, and optional metadata for execution."""

    graph: StageGraph
    stage_name: str
    run_id: str
    sample_id: int
    sample_attempt: int
    input_sha256: str
    metrics: Mapping[str, float] | None = None
    diagnostics: Mapping[str, str] | None = None


@dataclass(frozen=True)
class StageExecutionResult:
    """Outcome of running or reusing one checkpointed stage."""

    stage_name: str
    stage_execution_id: str
    status: StageStatus
    payload: Any
    artifact: ArtifactRef | None
    skipped: bool


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class StageExecutor:
    """Execute one Stage under a fenced lease and publish its checkpoint."""

    def __init__(
        self,
        run_store: RunStore,
        artifact_store: ArtifactStore,
        owner_id: str,
        lease_ttl_seconds: float = 6 * 60 * 60,
    ) -> None:
        if lease_ttl_seconds <= 0:
            raise ValueError("lease_ttl_seconds must be positive")
        self.run_store = run_store
        self.artifact_store = artifact_store
        self.owner_id = owner_id
        self.lease_ttl_seconds = lease_ttl_seconds

    @staticmethod
    def _artifact_path(stage_execution_id: str, epoch: int) -> str:
        return f"stages/{stage_execution_id}/e{epoch}.json"

    def _load_completed(
        self,
        stage_execution_id: str,
        input_sha256: str,
    ) -> StageExecutionResult | None:
        state = self.run_store.get_stage_state(stage_execution_id)
        if state is None or state.status != StageStatus.SUCCEEDED:
            return None
        if state.input_sha256 != input_sha256:
            raise StageCorruption(f"completed Stage input hash differs: {state.stage_name}")
        if state.result is None or len(state.result.artifacts) != 1:
            raise StageCorruption(
                f"completed Stage must contain exactly one artifact: {state.stage_name}"
            )
        artifact = state.result.artifacts[0]
        try:
            payload = self.artifact_store.read_json(artifact)
        except ArtifactIntegrityError as exc:
            raise StageCorruption(
                f"completed Stage artifact is invalid: {state.stage_name}: {exc}"
            ) from exc
        return StageExecutionResult(
            stage_name=state.stage_name,
            stage_execution_id=stage_execution_id,
            status=StageStatus.SUCCEEDED,
            payload=payload,
            artifact=artifact,
            skipped=True,
        )

    @staticmethod
    def _event(event_type: str, state: StageState) -> Event:
        return Event(
            schema_version=1,
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            actor=EventActor.BUSINESS,
            occurred_at=_utc_now(),
            context=EventContext(
                run_id=state.run_id,
                sample_id=state.sample_id,
                sample_attempt=state.sample_attempt,
                stage_execution_id=state.stage_execution_id,
                stage_name=state.stage_name,
            ),
            payload={"stage_state": state},
        )

    def _commit_failure(
        self,
        request: StageExecutionRequest,
        stage_execution_id: str,
        lease: Lease,
        error: BaseException,
    ) -> None:
        is_policy_blocked = (
            getattr(error, "exit_code", None) == 86
            or error.__class__.__name__ == "ContentPolicyRejected"
        )
        status = StageStatus.BLOCKED if is_policy_blocked else StageStatus.FAILED
        event_type = "stage.blocked" if status == StageStatus.BLOCKED else "stage.failed"
        result = StageResult(
            status=status,
            diagnostics={
                "error_type": error.__class__.__name__,
                "error": str(error)[:2000],
            },
        )
        state = StageState(
            stage_execution_id=stage_execution_id,
            run_id=request.run_id,
            sample_id=request.sample_id,
            sample_attempt=request.sample_attempt,
            stage_name=request.stage_name,
            input_sha256=request.input_sha256,
            status=status,
            updated_at=_utc_now(),
            result=result,
        )
        event = self._event(event_type, state)
        self.run_store.commit_stage(event, state, lease)

    def _publish_success(
        self,
        node: StageNode,
        request: StageExecutionRequest,
        lease: Lease,
        payload: Any,
    ) -> StageExecutionResult:
        stage_execution_id = lease.resource_id
        artifact = self.artifact_store.put_json(
            self._artifact_path(stage_execution_id, lease.epoch),
            payload,
        )
        result = StageResult(
            status=StageStatus.SUCCEEDED,
            artifacts=(artifact,),
            metrics=dict(request.metrics or {}),
            diagnostics=dict(request.diagnostics or {}),
        )
        state = StageState(
            stage_execution_id=stage_execution_id,
            run_id=request.run_id,
            sample_id=request.sample_id,
            sample_attempt=request.sample_attempt,
            stage_name=node.name,
            input_sha256=request.input_sha256,
            status=StageStatus.SUCCEEDED,
            updated_at=_utc_now(),
            result=result,
        )
        event = self._event("stage.completed", state)
        self.run_store.commit_stage(event, state, lease)
        return StageExecutionResult(
            stage_name=node.name,
            stage_execution_id=stage_execution_id,
            status=StageStatus.SUCCEEDED,
            payload=payload,
            artifact=artifact,
            skipped=False,
        )

    def execute(
        self,
        request: StageExecutionRequest,
        handler: StageHandler,
    ) -> StageExecutionResult:
        """Execute a stage under a fenced lease, or return its validated checkpoint."""
        node = request.graph.get(request.stage_name)
        execution_ids = request.graph.execution_ids(
            request.run_id, request.sample_id, request.sample_attempt
        )
        stage_execution_id = execution_ids[request.stage_name]
        completed = self._load_completed(stage_execution_id, request.input_sha256)
        if completed is not None:
            return completed

        lease = self.run_store.acquire_lease(
            stage_execution_id,
            self.owner_id,
            self.lease_ttl_seconds,
        )
        try:
            payload = handler()
        except Exception as exc:
            self._commit_failure(request, stage_execution_id, lease, exc)
            raise
        try:
            return self._publish_success(node, request, lease, payload)
        except Exception as exc:
            if isinstance(exc, (StageExecutionError, ArtifactIntegrityError)):
                raise
            raise StageExecutionError(
                f"Stage checkpoint publication failed: {node.name}: {exc}"
            ) from exc


__all__ = [
    "StageCorruption",
    "StageExecutionError",
    "StageExecutionRequest",
    "StageExecutionResult",
    "StageExecutor",
    "StageHandler",
]
