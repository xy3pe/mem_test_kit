"""Execute one turn while persisting a resumable checkpoint."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from ..contracts.governance import TurnCheckpointKey, TurnCheckpointStatus
from ..storage.turn_checkpoints import TurnCheckpointStore


T = TypeVar("T")


@dataclass(frozen=True)
class CheckpointedTurnResult(Generic[T]):
    skipped: bool
    value: T | None


def execute_checkpointed_turn(
    store: TurnCheckpointStore,
    *,
    run_id: str,
    key: TurnCheckpointKey,
    session_id: str,
    affected_query_ids: tuple[str, ...],
    execute: Callable[[], T],
) -> CheckpointedTurnResult[T]:
    current = store.get(run_id, key)
    if current is not None and current.status is TurnCheckpointStatus.COMPLETED:
        return CheckpointedTurnResult(skipped=True, value=None)

    store.begin(
        run_id,
        key,
        session_id=session_id,
        affected_query_ids=affected_query_ids,
    )
    try:
        value = execute()
    except Exception as exc:
        store.fail(
            run_id,
            key,
            error_class=type(exc).__name__,
            blocked=(
                getattr(exc, "exit_code", None) == 86
                or type(exc).__name__ == "ContentPolicyRejected"
            ),
        )
        raise
    store.complete(run_id, key)
    return CheckpointedTurnResult(skipped=False, value=value)


__all__ = ["CheckpointedTurnResult", "execute_checkpointed_turn"]
