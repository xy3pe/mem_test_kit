"""Execute one turn while persisting a resumable checkpoint."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from mem_eval.common.contracts.governance import TurnCheckpointKey, TurnCheckpointStatus
from mem_eval.storage.turn_checkpoints import TurnCheckpointStore

T = TypeVar("T")

_CONTENT_POLICY_EXIT_CODE = 86


@dataclass(frozen=True)
class CheckpointedTurnResult(Generic[T]):
    """Outcome of a single checkpointed turn execution."""

    skipped: bool
    value: T | None


def _is_content_policy_block(exc: Exception) -> bool:
    return (
        getattr(exc, "exit_code", None) == _CONTENT_POLICY_EXIT_CODE
        or type(exc).__name__ == "ContentPolicyRejected"
    )


def execute_checkpointed_turn(
    store: TurnCheckpointStore,
    *,
    run_id: str,
    key: TurnCheckpointKey,
    execute: Callable[[], T],
    **options: Any,
) -> CheckpointedTurnResult[T]:
    """Execute ``execute`` once per completed checkpoint key, persisting failure status.

    Accepted keyword options:
        session_id: Session identifier recorded on the checkpoint row.
        affected_query_ids: Tuple of query IDs dependent on this turn.
    """
    session_id = str(options.pop("session_id", ""))
    affected_query_ids = tuple(options.pop("affected_query_ids", ()))
    if options:
        raise TypeError(f"unexpected checkpoint options: {sorted(options)}")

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
            blocked=_is_content_policy_block(exc),
        )
        raise
    store.complete(run_id, key)
    return CheckpointedTurnResult(skipped=False, value=value)


__all__ = ["CheckpointedTurnResult", "execute_checkpointed_turn"]
