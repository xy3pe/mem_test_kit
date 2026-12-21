"""Memory write-trace reader: merges canonical histories with history-build artifacts."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mem_eval_workbench.server.services.explorer_builds import resolve_run_dir

_PAGE_DEFAULT = 20
_PAGE_MAX = 100
_VALID_STATUSES = frozenset({"all", "persisted", "unmapped", "rejected", "gold"})


def as_mapping(value: Any) -> Mapping[str, Any]:
    """Return *value* when it is a Mapping, otherwise an empty dict."""
    return value if isinstance(value, Mapping) else {}


def unit_text_parts(unit: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return ``(l0, l1, body)`` text extracted from either new or legacy memory unit schema."""
    layers = as_mapping(unit.get("layers"))
    l0 = str(layers.get("l0") or unit.get("l0_abstract") or "").strip()
    l1 = str(layers.get("l1") or unit.get("l1_overview") or "").strip()
    segs = unit.get("segments")
    seg_parts: list[str] = []
    if isinstance(segs, list):
        for seg in segs:
            if isinstance(seg, Mapping) and seg.get("content"):
                seg_parts.append(str(seg["content"]))
            elif isinstance(seg, str) and seg:
                seg_parts.append(seg)
    body = "\n".join(seg_parts).strip() or str(unit.get("content") or "").strip()
    return l0, l1, body


def unit_preview(unit: Mapping[str, Any], *, max_chars: int = 260) -> str:
    """Return a concise single-string preview for a persisted memory unit."""
    l0, l1, body = unit_text_parts(unit)
    text = l0 or l1 or body
    return text[:max_chars] if max_chars > 0 else text


def compact_unit_summary(unit: Mapping[str, Any]) -> dict[str, Any]:
    """Build compact persisted unit summary for write-trace cards."""
    temp = as_mapping(unit.get("temporal"))
    return {
        "id": str(unit.get("id") or ""),
        "tier": str(unit.get("tier") or ""),
        "lifecycle": str(unit.get("lifecycle") or ""),
        "preview": unit_preview(unit),
        "temporal": dict(temp),
        "exists_in_snapshot": True,
    }


def export_unit_summary(unit: Mapping[str, Any]) -> dict[str, Any]:
    """Build structured unit summary for ``evidence_writes[].persisted_units`` in exports."""
    l0, l1, body = unit_text_parts(unit)
    temp = as_mapping(unit.get("temporal"))
    tags = [str(t) for t in (unit.get("tags") or ()) if t]
    return {
        "id": str(unit.get("id") or ""),
        "tier": str(unit.get("tier") or ""),
        "lifecycle": str(unit.get("lifecycle") or ""),
        "l0": l0,
        "l1": l1,
        "content": body,
        "temporal": dict(temp),
        "tags": tags,
    }


def read_raw_history_events(
    folder: Path, store_id: str, expected_history_id: str
) -> tuple[bool, list[dict[str, Any]]]:
    """Load ordered input events from ``canonical/histories/{store_id}.json`` when present."""
    hist_dir = resolve_run_dir(folder) / "artifacts" / "canonical" / "histories"
    hist_path = hist_dir / f"{store_id}.json"
    if not hist_path.is_file():
        return False, []
    try:
        doc = json.loads(hist_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, []
    if not isinstance(doc, Mapping):
        return False, []
    inner = as_mapping(doc.get("history"))
    file_hid = str(inner.get("history_id") or doc.get("history_id") or "").strip()
    if file_hid and expected_history_id and file_hid != expected_history_id:
        return False, []
    inner_events = inner.get("events")
    raw_events = inner_events if isinstance(inner_events, list) else doc.get("events")
    if not isinstance(raw_events, list):
        return False, []
    events: list[dict[str, Any]] = []
    for item in raw_events:
        if not isinstance(item, Mapping):
            continue
        meta = as_mapping(item.get("metadata"))
        events.append(
            {
                "event_id": str(item.get("event_id") or ""),
                "session_id": str(item.get("session_id") or ""),
                "turn_id": str(item.get("turn_id") or ""),
                "role": str(item.get("role") or meta.get("speaker") or ""),
                "timestamp": str(item.get("timestamp") or ""),
                "content": str(item.get("content") or ""),
            }
        )
    return True, events


def _first_session(raw_val: Any) -> str:
    if isinstance(raw_val, list):
        for item in raw_val:
            if item is not None and str(item).strip():
                return str(item).strip()
        return ""
    return str(raw_val).strip() if raw_val is not None else ""


def extract_failed_adds(
    build_doc: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract normalized failed-add list and ``event_id -> failure`` map from a build artifact."""
    raw = build_doc.get("failed_adds")
    if not isinstance(raw, list):
        prov = build_doc.get("provenance")
        raw = prov.get("failed_adds") if isinstance(prov, Mapping) else None
    if not isinstance(raw, list):
        raw = build_doc.get("failed_add_events")
    items: list[dict[str, Any]] = []
    by_eid: dict[str, Any] = {}
    if not isinstance(raw, list):
        return items, by_eid
    for entry in raw:
        if isinstance(entry, Mapping):
            rec = dict(entry)
            eid = str(rec.get("event_id") or rec.get("seed_key") or "").strip()
            items.append(rec)
            if eid and eid not in by_eid:
                by_eid[eid] = rec
        elif isinstance(entry, str) and entry.strip():
            eid = entry.strip()
            rec = {"event_id": eid, "reason": "add_failed"}
            items.append(rec)
            by_eid.setdefault(eid, rec)
    return items, by_eid


def _index_observer_events(observer: Any) -> dict[str, list[dict[str, Any]]]:
    by_key: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(observer, Mapping):
        return by_key
    for bucket_name in ("extractions", "stages"):
        raw = observer.get(bucket_name)
        if not isinstance(raw, list):
            continue
        for entry in raw:
            if not isinstance(entry, Mapping):
                continue
            ctx = as_mapping(entry.get("context"))
            key = str(
                ctx.get("seed_key") or ctx.get("event_id") or ctx.get("turn_id") or ""
            ).strip()
            if not key:
                continue
            by_key.setdefault(key, []).append({"kind": bucket_name, **dict(entry)})
    return by_key


def _fallback_events_from_build(
    key2ids: Mapping[str, Any],
    key_sessions: Mapping[str, Any],
    failed_by_eid: Mapping[str, Any],
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    ordered_keys: list[str] = []
    for mapping in (key2ids, key_sessions, failed_by_eid):
        for raw_key in mapping:
            key = str(raw_key)
            if key and key not in seen:
                seen.add(key)
                ordered_keys.append(key)
    return [
        {
            "event_id": key,
            "session_id": _first_session(key_sessions.get(key)),
            "turn_id": key,
            "role": "",
            "timestamp": "",
            "content": "",
        }
        for key in ordered_keys
    ]


def _normalize_str_set(raw: Any) -> set[str]:
    if not isinstance(raw, list):
        return set()
    return {str(x).strip() for x in raw if x is not None and str(x).strip()}


def _write_item_blob(item: Mapping[str, Any]) -> str:
    parts = [
        str(item.get("event_id") or ""),
        str(item.get("session_id") or ""),
        str(item.get("turn_id") or ""),
        str(item.get("role") or ""),
        str(item.get("timestamp") or ""),
        str(item.get("content") or ""),
    ]
    for unit in item.get("persisted_units") or ():
        if isinstance(unit, Mapping):
            parts.append(str(unit.get("id") or ""))
            parts.append(str(unit.get("preview") or ""))
    return " ".join(parts).casefold()


def _parse_writes_params(payload: Mapping[str, Any]) -> tuple[str, int, int]:
    status_filter = str(payload.get("status") or "all").strip().lower()
    if status_filter not in _VALID_STATUSES:
        raise ValueError("status 必须为 all、persisted、unmapped、rejected 或 gold")
    limit = payload.get("limit", _PAGE_DEFAULT)
    offset = payload.get("offset", 0)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _PAGE_MAX:
        raise ValueError(f"limit 必须是 1 至 {_PAGE_MAX} 的整数")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须是非负整数")
    return status_filter, offset, limit


def _index_scoped_units(
    build_doc: Mapping[str, Any], scope: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    raw_units = build_doc.get("persisted_units")
    units_by_id: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_units, list):
        return units_by_id
    for unit in raw_units:
        if isinstance(unit, dict) and unit.get("scope") == scope and unit.get("id"):
            units_by_id[str(unit["id"])] = unit
    return units_by_id


def _build_write_rows(
    events: list[dict[str, Any]],
    build_doc: Mapping[str, Any],
    units_by_id: Mapping[str, dict[str, Any]],
    gold_eids: set[str],
    gold_sids: set[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    key2ids = as_mapping(build_doc.get("key2ids"))
    key_sessions = as_mapping(build_doc.get("key_sessions"))
    _, failed_by_eid = extract_failed_adds(build_doc)
    observer_by_key = _index_observer_events(build_doc.get("observer"))
    counts = {"all": 0, "persisted": 0, "unmapped": 0, "rejected": 0, "gold": 0}
    rows: list[dict[str, Any]] = []
    for seq, ev in enumerate(events, start=1):
        eid = ev["event_id"]
        sid = ev["session_id"] or _first_session(key_sessions.get(eid))
        raw_uids = key2ids.get(eid)
        uids = [str(x) for x in raw_uids if x] if isinstance(raw_uids, list) else []
        matched = [compact_unit_summary(units_by_id[uid]) for uid in uids if uid in units_by_id]
        rejection = failed_by_eid.get(eid)
        st_val = "rejected" if rejection is not None else ("persisted" if uids else "unmapped")
        is_gold = (bool(eid) and eid in gold_eids) or (bool(sid) and sid in gold_sids)
        counts["all"] += 1
        counts[st_val] += 1
        if is_gold:
            counts["gold"] += 1
        rows.append(
            {
                "seq": seq,
                "event_id": eid,
                "session_id": sid,
                "turn_id": ev["turn_id"],
                "role": ev["role"],
                "timestamp": ev["timestamp"],
                "content": ev["content"],
                "status": st_val,
                "is_gold": is_gold,
                "rejection": rejection,
                "unit_ids": uids,
                "persisted_units": matched,
                "observer_events": observer_by_key.get(eid, []),
            }
        )
    return rows, counts


def writes_list(
    folder: Path,
    store_path: Path,
    scope: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    build_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build paginated, filterable write-trace rows for one history store."""
    status_filter, offset, limit = _parse_writes_params(payload)
    doc = (
        build_doc
        if isinstance(build_doc, Mapping)
        else json.loads(store_path.read_text(encoding="utf-8"))
    )
    history_id = str(doc.get("history_id") or store_path.stem)
    key2ids = as_mapping(doc.get("key2ids"))
    key_sessions = as_mapping(doc.get("key_sessions"))
    _, failed_by_eid = extract_failed_adds(doc)
    units_by_id = _index_scoped_units(doc, scope)

    has_raw, events = read_raw_history_events(folder, store_path.stem, history_id)
    if not has_raw:
        events = _fallback_events_from_build(key2ids, key_sessions, failed_by_eid)

    gold_eids = _normalize_str_set(payload.get("gold_event_ids"))
    gold_sids = _normalize_str_set(payload.get("gold_session_ids"))
    rows, counts = _build_write_rows(events, doc, units_by_id, gold_eids, gold_sids)

    filtered = rows
    if status_filter == "gold":
        filtered = [r for r in filtered if r["is_gold"]]
    elif status_filter != "all":
        filtered = [r for r in filtered if r["status"] == status_filter]
    tokens = str(payload.get("query") or "").strip().casefold().split()
    if tokens:
        filtered = [r for r in filtered if all(tok in _write_item_blob(r) for tok in tokens)]

    return {
        "history_id": history_id,
        "has_raw_history": has_raw,
        "add_infer": doc.get("add_infer"),
        "counts": counts,
        "count": len(filtered),
        "total_count": counts["all"],
        "offset": offset,
        "limit": limit,
        "items": filtered[offset : offset + limit],
    }


__all__ = [
    "as_mapping",
    "compact_unit_summary",
    "export_unit_summary",
    "extract_failed_adds",
    "read_raw_history_events",
    "unit_preview",
    "unit_text_parts",
    "writes_list",
]
