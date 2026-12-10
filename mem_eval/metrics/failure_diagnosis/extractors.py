"""Gold-event, history-build provenance, and retrieved-context extractors."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mem_eval.metrics.failure_diagnosis.taxonomy import (
    as_str_list,
    clean_text,
    clip_text,
    safe_rank,
)


def _identity_sanitize(text: str) -> str:
    return text


@dataclass(frozen=True)
class ContextNormalizeOptions:
    """Options controlling retrieved-context normalization."""

    events_by_item: Sequence[Sequence[str]] = ()
    sessions_by_item: Sequence[Sequence[str]] = ()
    units_by_id: Mapping[str, Mapping[str, Any]] | None = None
    top_k: int | None = None
    sanitize: Callable[[str], str] = _identity_sanitize
    keep_full_content: bool = False


def _gold_event_entry(
    eid: str,
    ev: Mapping[str, Any] | None,
    sanitize: Callable[[str], str],
) -> dict[str, Any]:
    if ev is None:
        return {
            "kind": "event",
            "event_id": eid,
            "session_id": "",
            "timestamp": "",
            "speaker": "",
            "text": "",
        }
    raw_meta = ev.get("metadata")
    ev_meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_text = ev.get("content")
    if raw_text is None or raw_text == "":
        raw_text = ev.get("text")
    return {
        "kind": "event",
        "event_id": eid,
        "session_id": str(ev.get("session_id") or ""),
        "timestamp": str(ev.get("timestamp") or ""),
        "speaker": str(ev_meta.get("speaker") or ev.get("speaker") or ev.get("role") or ""),
        "text": clean_text(raw_text, sanitize=sanitize, limit=500),
    }


def _gold_session_entry(
    sid: str,
    sess_events: Sequence[Mapping[str, Any]],
    sanitize: Callable[[str], str],
) -> dict[str, Any]:
    first_ts = next((str(e.get("timestamp") or "") for e in sess_events if e.get("timestamp")), "")
    preview_parts: list[str] = []
    turn_texts: list[str] = []
    for idx_e, ev in enumerate(sess_events):
        raw_meta = ev.get("metadata")
        ev_meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
        sp = str(ev_meta.get("speaker") or ev.get("speaker") or ev.get("role") or "")
        txt = str(ev.get("content") or ev.get("text") or "").strip()
        if txt:
            sanitized_turn = sanitize(txt)
            turn_texts.append(sanitized_turn)
            if idx_e < 3:
                preview_parts.append(f"{sp}: {sanitized_turn}" if sp else sanitized_turn)
    return {
        "kind": "session",
        "event_id": "",
        "session_id": sid,
        "timestamp": first_ts,
        "speaker": "",
        "text": clip_text(" | ".join(preview_parts), 500),
        "session_event_ids": [str(e.get("event_id")) for e in sess_events if e.get("event_id")],
        "session_turn_texts": turn_texts,
    }


def extract_gold_events(
    history_doc: Mapping[str, Any] | None,
    evidence_event_ids: Sequence[str],
    answer_session_ids: Sequence[str],
    *,
    sanitize: Callable[[str], str] = _identity_sanitize,
) -> tuple[dict[str, Any], ...]:
    """Resolve canonical gold evidence events (or session previews) from a history fixture."""
    history_obj = history_doc.get("history") if isinstance(history_doc, Mapping) else None
    raw_events = history_obj.get("events") if isinstance(history_obj, Mapping) else None
    events = raw_events if isinstance(raw_events, (list, tuple)) else ()
    by_event_id: dict[str, Mapping[str, Any]] = {}
    by_session_id: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        eid = str(ev.get("event_id") or "")
        sid = str(ev.get("session_id") or "")
        if eid:
            by_event_id[eid] = ev
        if sid:
            by_session_id[sid].append(ev)

    if evidence_event_ids:
        return tuple(
            _gold_event_entry(str(eid), by_event_id.get(str(eid)), sanitize)
            for eid in evidence_event_ids
        )
    if answer_session_ids:
        return tuple(
            _gold_session_entry(str(sid), by_session_id.get(str(sid)) or (), sanitize)
            for sid in answer_session_ids
        )
    return ()


def _parse_persisted_unit(
    unit: Mapping[str, Any], sanitize: Callable[[str], str]
) -> dict[str, Any]:
    uid = str(unit.get("id") or "")
    segments = unit.get("segments")
    content_parts = [
        str(seg.get("content") or "").strip()
        for seg in (segments if isinstance(segments, (list, tuple)) else ())
        if isinstance(seg, Mapping) and str(seg.get("content") or "").strip()
    ]
    raw_temporal = unit.get("temporal")
    temporal: Mapping[str, Any] = raw_temporal if isinstance(raw_temporal, Mapping) else {}
    raw_sys_meta = unit.get("system_metadata")
    sys_meta: Mapping[str, Any] = raw_sys_meta if isinstance(raw_sys_meta, Mapping) else {}
    ts = str(
        temporal.get("t_event") or temporal.get("t_message") or sys_meta.get("timestamp") or ""
    )
    return {
        "unit_id": uid,
        "content": clean_text(" ".join(content_parts), sanitize=sanitize, limit=400),
        "timestamp": ts,
        "speaker": str(sys_meta.get("speaker") or ""),
        "session_id": str(sys_meta.get("session_id") or ""),
        "turn_id": str(sys_meta.get("turn_id") or ""),
    }


def _resolve_provenance_chains(
    raw_units_by_id: Mapping[str, Mapping[str, Any]],
    direct_events_by_unit: Mapping[str, set[str]],
) -> dict[str, tuple[str, ...]]:
    resolved: dict[str, tuple[str, ...]] = {}

    def _resolve_events(uid: str, visited: frozenset[str]) -> tuple[str, ...]:
        if uid in visited:
            return ()
        if uid in resolved:
            return resolved[uid]
        raw_u = raw_units_by_id.get(uid)
        sources: set[str] = set()
        if isinstance(raw_u, Mapping):
            parents = as_str_list(raw_u.get("provenance"))
            src_ref = raw_u.get("source_ref")
            if isinstance(src_ref, str) and src_ref.strip():
                parents.append(src_ref.strip())
            next_visited = visited | {uid}
            for parent in parents:
                sources.update(_resolve_events(parent, next_visited))
        sources.update(direct_events_by_unit.get(uid, ()))
        return tuple(sorted(sources))

    for uid in raw_units_by_id.keys() | direct_events_by_unit.keys():
        resolved[uid] = _resolve_events(uid, frozenset())
    return resolved


def extract_history_build_index(
    history_build_doc: Mapping[str, Any] | None,
    *,
    sanitize: Callable[[str], str] = _identity_sanitize,
) -> dict[str, Any]:
    """Build event_id -> persisted_units and unit_id -> metadata indexes with provenance chains."""
    if not isinstance(history_build_doc, Mapping):
        return {"has_build": False, "units_by_id": {}, "units_by_event": {}}

    units_by_id: dict[str, dict[str, Any]] = {}
    raw_units_by_id: dict[str, Mapping[str, Any]] = {}
    raw_persisted = history_build_doc.get("persisted_units")
    for unit in raw_persisted if isinstance(raw_persisted, (list, tuple)) else ():
        if not isinstance(unit, Mapping):
            continue
        uid = str(unit.get("id") or "")
        if not uid:
            continue
        raw_units_by_id[uid] = unit
        units_by_id[uid] = _parse_persisted_unit(unit, sanitize)

    direct_events_by_unit: dict[str, set[str]] = defaultdict(set)
    key2ids = history_build_doc.get("key2ids")
    if isinstance(key2ids, Mapping):
        for eid, uids in key2ids.items():
            for uid in as_str_list(uids):
                direct_events_by_unit[uid].add(str(eid))

    resolved_events_by_unit = _resolve_provenance_chains(raw_units_by_id, direct_events_by_unit)
    units_by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_event_units: dict[str, set[str]] = defaultdict(set)
    for uid, info in units_by_id.items():
        for eid in resolved_events_by_unit.get(uid, ()):
            if uid not in seen_event_units[eid]:
                seen_event_units[eid].add(uid)
                units_by_event[eid].append(info)

    return {
        "has_build": True,
        "units_by_id": units_by_id,
        "units_by_event": dict(units_by_event),
    }


def _finite_score(score: Any) -> float | None:
    if (
        isinstance(score, (int, float))
        and not isinstance(score, bool)
        and math.isfinite(float(score))
    ):
        return round(float(score), 6)
    return None


def _resolve_ids(
    item: Mapping[str, Any],
    idx: int,
    primary_key: str,
    fallback_rows: Sequence[Sequence[str]],
    alt_key: str,
) -> list[str]:
    if primary_key in item:
        return as_str_list(item.get(primary_key))
    if idx - 1 < len(fallback_rows) and as_str_list(fallback_rows[idx - 1]):
        return as_str_list(fallback_rows[idx - 1])
    if alt_key in item:
        return as_str_list(item.get(alt_key))
    return []


def normalize_agent_memory_contexts(
    ranked_items: Sequence[Mapping[str, Any]],
    options: ContextNormalizeOptions | None = None,
    **kwargs: Any,
) -> tuple[dict[str, Any], ...]:
    """Convert ranked_items / retrieved_contexts into uniform compact records."""
    opts = options if options is not None else ContextNormalizeOptions(**kwargs)
    limit = opts.top_k if opts.top_k is not None else len(ranked_items)
    rows: list[dict[str, Any]] = []
    for idx, item in enumerate(ranked_items[:limit], start=1):
        if not isinstance(item, Mapping):
            continue
        uid = str(item.get("unit_id") or item.get("native_id") or item.get("id") or "")
        raw_sys_meta = item.get("system_metadata")
        sys_meta: Mapping[str, Any] = raw_sys_meta if isinstance(raw_sys_meta, Mapping) else {}
        unit_info = (opts.units_by_id or {}).get(uid, {})
        raw_ts = (
            item.get("timestamp")
            or sys_meta.get("t_event")
            or sys_meta.get("t_message")
            or sys_meta.get("timestamp")
            or unit_info.get("timestamp")
            or ""
        )
        ev_ids = _resolve_ids(item, idx, "event_ids", opts.events_by_item, "source_event_ids")
        sess_ids = _resolve_ids(
            item, idx, "session_ids", opts.sessions_by_item, "source_session_ids"
        )
        raw_content = opts.sanitize(str(item.get("content") or "").strip())
        rec: dict[str, Any] = {
            "rank": safe_rank(item.get("rank"), fallback=idx),
            "unit_id": uid,
            "score": _finite_score(item.get("score")),
            "timestamp": str(raw_ts),
            "speaker": str(
                item.get("speaker") or sys_meta.get("speaker") or unit_info.get("speaker") or ""
            ),
            "session_id": str(
                item.get("session_id")
                or sys_meta.get("session_id")
                or (sess_ids[0] if sess_ids else "")
                or unit_info.get("session_id")
                or ""
            ),
            "event_ids": ev_ids,
            "session_ids": sess_ids,
            "content": clip_text(raw_content, 450),
        }
        if opts.keep_full_content:
            rec["_full_content"] = raw_content
        rows.append(rec)
    return tuple(rows)


def normalize_competitor_contexts(
    hits: Sequence[Mapping[str, Any]],
    *,
    top_k: int | None = None,
    sanitize: Callable[[str], str] = _identity_sanitize,
    keep_full_content: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Convert competitor evidence hits into uniform compact records."""
    limit = top_k if top_k is not None else len(hits)
    rows: list[dict[str, Any]] = []
    for idx, hit in enumerate(hits[:limit], start=1):
        if not isinstance(hit, Mapping):
            continue
        ev_ids = as_str_list(hit.get("event_ids"))
        sess_ids = as_str_list(hit.get("session_ids"))
        if hit.get("session_id") and str(hit["session_id"]) not in sess_ids:
            sess_ids.append(str(hit["session_id"]))
        raw_content = sanitize(str(hit.get("content") or "").strip())
        rec: dict[str, Any] = {
            "rank": safe_rank(hit.get("rank"), fallback=idx),
            "unit_id": str(hit.get("id") or hit.get("unit_id") or ""),
            "score": _finite_score(hit.get("score")),
            "timestamp": str(hit.get("timestamp") or hit.get("created_at") or ""),
            "speaker": str(hit.get("speaker") or ""),
            "session_id": str(hit.get("session_id") or ""),
            "event_ids": ev_ids,
            "session_ids": sess_ids,
            "content": clip_text(raw_content, 450),
        }
        if keep_full_content:
            rec["_full_content"] = raw_content
        rows.append(rec)
    return tuple(rows)


__all__ = [
    "ContextNormalizeOptions",
    "extract_gold_events",
    "extract_history_build_index",
    "normalize_agent_memory_contexts",
    "normalize_competitor_contexts",
]
