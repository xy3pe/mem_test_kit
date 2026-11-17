"""Append-only canonical content-policy incident registry."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from ..contracts.governance import (
    ContentPolicyAttribution,
    ContentPolicyIncident,
)


class ContentPolicyIncidentRegistry:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, incident: ContentPolicyIncident) -> None:
        if not isinstance(incident, ContentPolicyIncident):
            raise ValueError("registry only accepts ContentPolicyIncident values")
        rows = (
            tuple(self.load()) if self.path.exists() else ()
        )
        for existing in rows:
            if existing.incident_id != incident.incident_id:
                continue
            if existing != incident:
                raise ValueError(
                    f"conflicting content-policy incident: {incident.incident_id}"
                )
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(incident)
        payload["attribution"] = incident.attribution.value
        payload["affected_query_ids"] = list(incident.affected_query_ids)
        line = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        descriptor = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(descriptor, line)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def load(self) -> tuple[ContentPolicyIncident, ...]:
        if not self.path.is_file():
            return ()
        incidents: list[ContentPolicyIncident] = []
        seen: set[str] = set()
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                    incident = ContentPolicyIncident(
                        incident_id=str(raw["incident_id"]),
                        dataset_id=str(raw["dataset_id"]),
                        history_id=str(raw["history_id"]),
                        stage=str(raw["stage"]),
                        attribution=ContentPolicyAttribution(raw["attribution"]),
                        session_id=str(raw.get("session_id", "")),
                        turn_id=str(raw.get("turn_id", "")),
                        query_id=str(raw.get("query_id", "")),
                        affected_query_ids=tuple(raw.get("affected_query_ids", ())),
                        reason=str(raw.get("reason", "")),
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"invalid content-policy registry row {line_number}: {exc}"
                    ) from exc
                if incident.incident_id in seen:
                    raise ValueError(
                        "duplicate content-policy incident: "
                        f"{incident.incident_id}"
                    )
                seen.add(incident.incident_id)
                incidents.append(incident)
        return tuple(incidents)

    def __iter__(self) -> Iterator[ContentPolicyIncident]:
        return iter(self.load())


__all__ = ["ContentPolicyIncidentRegistry"]
