"""Translate public query text and schema-temporal result provenance."""

from __future__ import annotations

import re
from typing import Any


_TIME_QUESTION = re.compile(
    r"\b(?:when (?:did|does|do|was|were|is|are|will|had|has|can)|"
    r"(?:what|which) (?:time|date|day|month|year|season|week|came first)|"
    r"how (?:long|many (?:days|weeks|months|years))|"
    r"(?:last|next|previous|following|this) (?:day|week|month|year|season)|"
    r"(?:days|weeks|months|years) ago|"
    r"before|after|earlier|later|first or|most recent|timeline|chronological)\b",
    re.IGNORECASE,
)


def temporal_extensions(
    question: str, *, enabled: bool, force: bool = False,
) -> dict[str, Any]:
    if enabled and force:
        from jiuwen_memory.retrieval.schema_temporal import SchemaTimeExtractor

        window = SchemaTimeExtractor().extract(question)
        value: dict[str, Any] = {"mode": "history", "include_undated": True}
        if window.found:
            value = {
                "mode": "range", "event_precision": window.precision.value,
                "include_undated": False,
            }
            if window.start is not None:
                value["event_from"] = window.start.isoformat()
            if window.end is not None:
                value["event_to"] = window.end.isoformat()
        return {"schema_temporal": value}
    if enabled and _TIME_QUESTION.search(question):
        return {"schema_temporal": {"mode": "history", "entity_limit": 200}}
    return {}


def ranked_provenance_units(result: Any) -> list[tuple[str, ...]]:
    """Use only property entries whose full rendered lines reached Answer."""
    temporal = getattr(result, "schema_temporal", None)
    entities = {entity.entity_id: entity for entity in temporal.entities} if temporal else {}
    ranked = []
    for item in result.items:
        metadata = item.system_metadata or {}
        if metadata.get("retrieval_view") != "schema_temporal_entity":
            ranked.append((str(item.unit_id),))
            continue
        from jiuwen_memory.retrieval.schema_temporal.formatter import _format_time

        entity = entities[str(item.unit_id)]
        header = [f"Entity: {entity.name or entity.entity_id}"]
        if entity.entity_type:
            header.append(f"Type: {entity.entity_type}")
        if entity.description:
            header.append(f"Description: {entity.description}")
        prefix = "\n".join(header)
        visible = []
        for name, timeline in entity.properties.items():
            prefix += f"\n\n{name}:"
            for entry in timeline:
                prefix += f"\n- {_format_time(entry)}: {entry.value}"
                if item.content.startswith(prefix):
                    visible.append(str(entry.unit_id))
        ranked.append(tuple(dict.fromkeys(visible)))
    return ranked
