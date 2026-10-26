"""Observer-only snapshots for SUT extraction and retrieval boundaries."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Protocol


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
    if is_dataclass(value):
        return {
            item.name: snapshot_value(getattr(value, item.name))
            for item in fields(value)
        }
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
    sample_id: str
    stage: str
    query_id: str = ""
    seed_key: str = ""


class EvaluationObserver(Protocol):
    def extraction_completed(
        self, context: Mapping[str, str], observation: Mapping[str, Any]
    ) -> None: ...

    def retrieval_completed(
        self, context: Mapping[str, str], observation: Mapping[str, Any]
    ) -> None: ...


class ArtifactObserver:
    """Collect immutable snapshots for later artifact publication."""

    def __init__(self) -> None:
        self._extractions: list[dict[str, Any]] = []
        self._retrievals: list[dict[str, Any]] = []

    def extraction_completed(
        self, context: Mapping[str, str], observation: Mapping[str, Any]
    ) -> None:
        self._extractions.append(
            {"context": dict(context), "observation": snapshot_value(observation)}
        )

    def retrieval_completed(
        self, context: Mapping[str, str], observation: Mapping[str, Any]
    ) -> None:
        self._retrievals.append(
            {"context": dict(context), "observation": snapshot_value(observation)}
        )

    @property
    def extraction_observations(self) -> list[dict[str, Any]]:
        return snapshot_value(self._extractions)

    @property
    def retrieval_observations(self) -> list[dict[str, Any]]:
        return snapshot_value(self._retrievals)

    def snapshot(self) -> Mapping[str, Any]:
        return {
            "schema_version": 1,
            "extraction_count": len(self._extractions),
            "retrieval_count": len(self._retrievals),
            "extractions": snapshot_value(self._extractions),
            "retrievals": snapshot_value(self._retrievals),
        }
