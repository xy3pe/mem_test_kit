"""Canonical event envelopes shared by business and gateway producers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from typing import Any

from mem_eval.common.contracts.serialization import (
    ContractError,
    canonical_json_bytes,
    require_text,
)


class EventContractError(ContractError):
    """An event violates envelope or secret-safety rules."""


class EventActor(str, Enum):
    CONTROL = "control"
    BUSINESS = "business"
    GATEWAY = "gateway"


@dataclass(frozen=True)
class EventContext:
    run_id: str
    shard_id: str | None = None
    worker_id: str | None = None
    sample_id: int | None = None
    sample_attempt: int | None = None
    stage_execution_id: str | None = None
    session_id: str | None = None
    stage_name: str | None = None
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        require_text(self.run_id, "event run_id")
        if self.sample_id is not None and self.sample_id < 0:
            raise EventContractError("event sample_id cannot be negative")
        if self.sample_attempt is not None and self.sample_attempt < 0:
            raise EventContractError("event sample_attempt cannot be negative")
        for name in (
            "shard_id",
            "worker_id",
            "stage_execution_id",
            "session_id",
            "stage_name",
            "correlation_id",
        ):
            value = getattr(self, name)
            if value is not None:
                require_text(value, f"event {name}")


@dataclass(frozen=True)
class Event:
    schema_version: int
    event_id: str
    event_type: str
    actor: EventActor
    occurred_at: str
    context: EventContext
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise EventContractError("unsupported event schema_version")
        require_text(self.event_id, "event_id")
        require_text(self.event_type, "event_type")
        require_text(self.occurred_at, "event occurred_at")
        if not isinstance(self.actor, EventActor):
            raise EventContractError("event actor must be EventActor")
        if not isinstance(self.context, EventContext):
            raise EventContractError("event context must be EventContext")
        if not isinstance(self.payload, Mapping):
            raise EventContractError("event payload must be a mapping")
        _reject_secrets(self.payload)


_SECRET_FIELDS = frozenset({"api_key", "authorization", "access_token", "secret", "password"})


def _reject_secrets(value: Any) -> None:
    if is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            _reject_secrets(getattr(value, item.name))
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in _SECRET_FIELDS:
                raise EventContractError(f"event payload contains secret field: {key}")
            _reject_secrets(item)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _reject_secrets(item)


def serialize_event(event: Event) -> bytes:
    """Serialize an event after enforcing the payload secret boundary."""
    if not isinstance(event, Event):
        raise EventContractError("event must be Event")
    _reject_secrets(event.payload)
    return canonical_json_bytes(event)


__all__ = [
    "Event",
    "EventActor",
    "EventContext",
    "EventContractError",
    "serialize_event",
]
