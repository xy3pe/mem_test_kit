"""Observer-only snapshots for SUT extraction and retrieval boundaries."""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

OBSERVER_SNAPSHOT_SCHEMA_VERSION = 2


def snapshot_value(value: Any) -> Any:
    """Return a JSON-safe snapshot without mutating the observed object."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Path):
        return str(value)
    return _snapshot_container_or_object(value)


def _snapshot_container_or_object(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: snapshot_value(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): snapshot_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [snapshot_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        converted = [snapshot_value(item) for item in value]
        return sorted(
            converted,
            key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True),
        )
    return _snapshot_custom_object(value)


def _snapshot_custom_object(value: Any) -> Any:
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return snapshot_value(model_dump(mode="python"))
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return snapshot_value(to_dict())
    public = {
        str(key): snapshot_value(item)
        for key, item in getattr(value, "__dict__", {}).items()
        if not str(key).startswith("_")
    }
    if public:
        return public
    raise TypeError(f"unsupported SUT observation type: {type(value).__name__}")


@dataclass(frozen=True)
class ObservationContext:
    """Correlation context attached to a SUT observation event."""

    sample_id: str
    stage: str
    query_id: str = ""
    seed_key: str = ""


@dataclass(frozen=True)
class StageObservation:
    """Timing and item-count metrics for one observed SUT stage."""

    started_at: str
    duration_ms: float
    input_count: int
    output_count: int
    detail: Mapping[str, Any]


class EvaluationObserver(Protocol):
    """Observer-only hook interface invoked around SUT extraction and retrieval."""

    def extraction_completed(
        self,
        context: Mapping[str, str],
        observation: Mapping[str, Any],
    ) -> None: ...

    def retrieval_completed(
        self,
        context: Mapping[str, str],
        observation: Mapping[str, Any],
    ) -> None: ...

    def stage_completed(
        self,
        context: Mapping[str, str],
        stage: str,
        record: StageObservation,
    ) -> None: ...


class ArtifactObserver:
    """Collect immutable snapshots for later artifact publication."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._extractions: list[dict[str, Any]] = []
        self._retrievals: list[dict[str, Any]] = []
        self._stages: list[dict[str, Any]] = []

    def extraction_completed(
        self,
        context: Mapping[str, str],
        observation: Mapping[str, Any],
    ) -> None:
        item = {
            "context": dict(context),
            "observation": snapshot_value(observation),
        }
        with self._lock:
            self._extractions.append(item)

    def retrieval_completed(
        self,
        context: Mapping[str, str],
        observation: Mapping[str, Any],
    ) -> None:
        item = {
            "context": dict(context),
            "observation": snapshot_value(observation),
        }
        with self._lock:
            self._retrievals.append(item)

    def stage_completed(
        self,
        context: Mapping[str, str],
        stage: str,
        record: StageObservation,
    ) -> None:
        if not isinstance(stage, str) or not stage:
            raise ValueError("observed stage must be non-empty")
        if record.duration_ms < 0 or record.input_count < 0 or record.output_count < 0:
            raise ValueError("observed stage counters must be non-negative")
        item = {
            "context": dict(context),
            "stage": stage,
            "started_at": record.started_at,
            "duration_ms": float(record.duration_ms),
            "input_count": int(record.input_count),
            "output_count": int(record.output_count),
            "detail": snapshot_value(record.detail),
        }
        with self._lock:
            self._stages.append(item)

    @property
    def extraction_observations(self) -> list[dict[str, Any]]:
        return snapshot_value(self._extractions)

    @property
    def retrieval_observations(self) -> list[dict[str, Any]]:
        return snapshot_value(self._retrievals)

    @property
    def stages(self) -> list[dict[str, Any]]:
        return snapshot_value(self._stages)

    def snapshot(self) -> Mapping[str, Any]:
        return {
            "schema_version": OBSERVER_SNAPSHOT_SCHEMA_VERSION,
            "extraction_count": len(self._extractions),
            "retrieval_count": len(self._retrievals),
            "stage_count": len(self._stages),
            "extractions": snapshot_value(self._extractions),
            "retrievals": snapshot_value(self._retrievals),
            "stages": snapshot_value(self._stages),
        }


__all__ = [
    "OBSERVER_SNAPSHOT_SCHEMA_VERSION",
    "ArtifactObserver",
    "EvaluationObserver",
    "ObservationContext",
    "StageObservation",
    "snapshot_value",
]
