"""RunStore projection and artifact integrity diagnostics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from mem_eval.common.contracts.specs import StageState
from mem_eval.storage.artifact_store import ArtifactIntegrityError, ArtifactStore
from mem_eval.storage.run_store import RunStore

_TERMINAL_EVENT_TYPES = frozenset(
    {
        "stage.completed",
        "stage.failed",
        "stage.blocked",
        "stage.infra_deferred",
    }
)


@dataclass(frozen=True)
class DoctorIssue:
    """Single integrity or projection mismatch discovered by ``RunDoctor``."""

    code: str
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    """Structured result of running ``RunDoctor.diagnose`` on one run."""

    run_id: str
    issues: tuple[DoctorIssue, ...]
    checked_artifacts: int
    projection_rebuilt: bool

    @property
    def ok(self) -> bool:
        return not self.issues


class RunDoctor:
    """Read-only integrity checker and explicit projection replayer for RunStore runs."""

    def __init__(self, run_store: RunStore, artifact_store: ArtifactStore) -> None:
        self.run_store = run_store
        self.artifact_store = artifact_store

    def _check_stage_artifacts(
        self,
        states: Sequence[StageState],
    ) -> tuple[list[DoctorIssue], int]:
        issues: list[DoctorIssue] = []
        checked = 0
        for state in states:
            if state.result is None:
                issues.append(
                    DoctorIssue(
                        "missing_stage_result",
                        f"{state.stage_execution_id}: {state.stage_name}",
                    )
                )
                continue
            for artifact in state.result.artifacts:
                checked += 1
                try:
                    self.artifact_store.validate(artifact)
                except ArtifactIntegrityError as exc:
                    issues.append(
                        DoctorIssue(
                            "artifact_integrity",
                            f"{state.stage_execution_id}: {exc}",
                        )
                    )
        return issues, checked

    def _check_event_projection(
        self,
        run_id: str,
        states: Sequence[StageState],
    ) -> list[DoctorIssue]:
        issues: list[DoctorIssue] = []
        terminal_events = [
            event
            for event in self.run_store.list_events(run_id)
            if event.event_type in _TERMINAL_EVENT_TYPES
        ]
        event_states: dict[str, Mapping[str, object]] = {}
        for event in terminal_events:
            payload = event.payload.get("stage_state")
            if isinstance(payload, Mapping):
                event_states[str(payload.get("stage_execution_id", ""))] = payload
            else:
                issues.append(
                    DoctorIssue(
                        "event_projection_payload",
                        f"{event.event_id}: terminal event lacks stage_state",
                    )
                )
        projected_ids = {state.stage_execution_id for state in states}
        event_ids = set(event_states)
        missing = sorted(event_ids - projected_ids)
        extra = sorted(projected_ids - event_ids)
        if missing or extra:
            issues.append(
                DoctorIssue(
                    "projection_mismatch",
                    f"missing={missing} extra={extra}",
                )
            )
        return issues

    def diagnose(self, run_id: str, repair_projection: bool = False) -> DoctorReport:
        """Validate all stage artifacts and compare projected stage states against events."""
        states = self.run_store.list_stage_states(run_id)
        artifact_issues, checked = self._check_stage_artifacts(states)
        projection_issues = self._check_event_projection(run_id, states)
        issues = [*artifact_issues, *projection_issues]

        rebuilt = False
        if repair_projection:
            self.run_store.replay_stage_projection(run_id)
            rebuilt = True
            issues = [issue for issue in issues if issue.code != "projection_mismatch"]
        return DoctorReport(
            run_id=run_id,
            issues=tuple(issues),
            checked_artifacts=checked,
            projection_rebuilt=rebuilt,
        )


__all__ = ["DoctorIssue", "DoctorReport", "RunDoctor"]
