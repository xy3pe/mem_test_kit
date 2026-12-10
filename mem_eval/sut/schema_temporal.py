"""Translate public query text and schema-temporal result provenance."""

from __future__ import annotations

import re
from collections.abc import Mapping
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

_VALID_MODES = frozenset({"auto", "history", "latest", "range", "snapshot"})
_VALID_UNDATED = frozenset({"auto", "include", "exclude"})


def method_query_extensions(question: str, settings: Mapping[str, Any]) -> dict[str, Any]:
    """Build retrieval query extensions from method-layer schema-temporal settings."""
    extensions = temporal_extensions(
        question,
        enabled=settings.get("schema_temporal_enabled") is True,
        force=settings.get("schema_temporal_force_enabled") is True,
        settings=settings,
    )
    name = settings.get("evaluation_retrieval_pipeline")
    if name:
        extensions["retrieval_pipeline"] = name
    return extensions


def _extract_forced_temporal_value(question: str, mode: str) -> dict[str, Any]:
    from jiuwen_memory.retrieval.schema_temporal import SchemaTimeExtractor

    window = SchemaTimeExtractor().extract(question)
    value: dict[str, Any] = {"mode": "history", "include_undated": True}
    if window.found:
        value = {
            "mode": "range",
            "event_precision": window.precision.value,
            "include_undated": False,
        }
        if window.start is not None:
            value["event_from"] = window.start.isoformat()
        if window.end is not None:
            value["event_to"] = window.end.isoformat()
    if mode in ("history", "latest"):
        return {"mode": mode}
    if mode == "snapshot":
        if not window.found or not (window.end or window.start):
            raise ValueError("快照查询需要题目包含可解析的日期")
        return {"mode": mode, "event_at": (window.end or window.start).isoformat()}
    if mode == "range" and not window.found:
        raise ValueError("范围查询需要题目包含可解析的日期范围")
    return value


def temporal_extensions(
    question: str,
    *,
    enabled: bool,
    force: bool = False,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve schema-temporal query extension payload for one question."""
    if not enabled:
        return {}
    cfg = settings or {}
    mode = str(cfg.get("evaluation_temporal_mode", "auto"))
    undated = str(cfg.get("evaluation_include_undated", "auto"))
    if mode not in _VALID_MODES or undated not in _VALID_UNDATED:
        raise ValueError("无效的时序查询模式或无日期属性策略")
    if force or mode != "auto":
        value = _extract_forced_temporal_value(question, mode)
    elif _TIME_QUESTION.search(question):
        value = {"mode": "history", "entity_limit": 200}
    else:
        return {}
    if undated != "auto":
        value["include_undated"] = undated == "include"
    if "evaluation_temporal_include_archived" in cfg:
        value["include_archived"] = cfg["evaluation_temporal_include_archived"]
    if "evaluation_temporal_fallback_policy" in cfg:
        value["fallback_policy"] = cfg["evaluation_temporal_fallback_policy"]
    return {"schema_temporal": value}


def ranked_provenance_units(result: Any) -> list[tuple[str, ...]]:
    """Use only property entries whose full rendered lines reached Answer."""
    temporal = getattr(result, "schema_temporal", None)
    entities = {entity.entity_id: entity for entity in temporal.entities} if temporal else {}
    ranked: list[tuple[str, ...]] = []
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
        visible: list[str] = []
        for name, timeline in entity.properties.items():
            prefix += f"\n\n{name}:"
            for entry in timeline:
                prefix += f"\n- {_format_time(entry)}: {entry.value}"
                if item.content.startswith(prefix):
                    visible.append(str(entry.unit_id))
        ranked.append(tuple(dict.fromkeys(visible)))
    return ranked


__all__ = [
    "method_query_extensions",
    "ranked_provenance_units",
    "temporal_extensions",
]
