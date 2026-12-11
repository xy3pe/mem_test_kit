"""Offline memory snapshot, question index, and execution log pagination readers."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.engine.lifecycle.store_lifecycle import allocation_from_mapping

HASH_RE = re.compile(r"^[a-f0-9]{64}$")
LOG_BYTES = 64 * 1024
_PAGE_DEFAULT = 20
_PAGE_MAX = 100

DATASET_LABELS: dict[str, str] = {
    "locomo": "LoCoMo",
    "locomo_refined": "LoCoMo Refined",
    "longmemeval": "LongMemEval",
    "personamem": "PersonaMem",
    "beam": "BEAM",
    "halumem": "HaluMem",
    "perltqa_zh": "PerLTQA 中文",
    "timlmembench_zh": "TimlMemBench 中文",
    "lifebench_zh": "LifeBench 中文",
    "groupmembench": "GroupMemBench",
}


def build_dir(folder: Path) -> Path:
    """Return canonical history-builds artifact directory for a task folder."""
    return Path(folder) / "run" / "artifacts" / "canonical" / "history-builds"


def read_build_metadata(path: Path) -> tuple[str, dict[str, Any], Any]:
    """Read history_id, summary payload, and optional MemoryStoreAllocation from a build JSON."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    history_id = str(doc.get("history_id") or path.stem)
    alloc_raw = doc.get("memory_store_allocation")
    allocation = allocation_from_mapping(alloc_raw) if isinstance(alloc_raw, Mapping) else None
    return history_id, doc, allocation


@lru_cache(maxsize=64)
def _cached_report_questions(
    report_str: str,
    mtime_ns: int,
    size: int,
) -> tuple[tuple[dict[str, Any], ...], dict[str, tuple[dict[str, Any], ...]]]:
    del mtime_ns, size
    doc = json.loads(Path(report_str).read_text(encoding="utf-8"))
    sec3 = doc.get("3_question_results_and_accuracy") or {}
    raw_items = sec3.get("questions") if isinstance(sec3, Mapping) else []
    if not isinstance(raw_items, list):
        return (), {}
    by_history: dict[str, list[dict[str, Any]]] = {}
    all_rows: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        row = dict(item)
        all_rows.append(row)
        hid = str(row.get("history_id") or "")
        if hid:
            by_history.setdefault(hid, []).append(row)
    return tuple(all_rows), {k: tuple(v) for k, v in by_history.items()}


def report_questions_data(
    folder: Path,
) -> tuple[tuple[dict[str, Any], ...], dict[str, tuple[dict[str, Any], ...]]]:
    """Load report question rows and history-id index with stat-based caching."""
    report_path = Path(folder) / "run" / "daily_eval_report.json"
    try:
        st = report_path.stat()
    except OSError:
        return (), {}
    try:
        return _cached_report_questions(str(report_path.resolve()), st.st_mtime_ns, st.st_size)
    except (OSError, ValueError):
        return (), {}


def store_catalog(folder: Path, *, history: str | None = None) -> dict[str, Any]:
    """List available history build stores and summary metrics for a task."""
    bdir = build_dir(folder)
    _, by_history = report_questions_data(folder)
    stores: list[dict[str, Any]] = []
    if bdir.is_dir():
        for path in sorted(bdir.glob("*.json")):
            if not HASH_RE.fullmatch(path.stem):
                continue
            try:
                history_id, doc, allocation = read_build_metadata(path)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if history and history_id != history:
                continue
            qrows = by_history.get(history_id, ())
            failed = sum(1 for q in qrows if q.get("passed") is False)
            source_id = str(doc.get("source_id") or "")
            stores.append(
                {
                    "id": path.stem,
                    "history_id": history_id,
                    "source_id": source_id,
                    "dataset_label": DATASET_LABELS.get(source_id, source_id),
                    "has_allocation": allocation is not None,
                    "scope": asdict(allocation.scope) if allocation is not None else None,
                    "question_count": len(qrows),
                    "failed_count": failed,
                    "unit_count": int(
                        doc.get("persisted_unit_count") or len(doc.get("persisted_units") or ())
                    ),
                }
            )
    return {
        "stores": stores,
        "has_logs": (Path(folder) / "execution.log").is_file(),
    }


def task_questions_catalog(folder: Path) -> dict[str, Any]:
    """Return task-wide question list mapped to history store hashes."""
    all_rows, _ = report_questions_data(folder)
    bdir = build_dir(folder)
    history_to_store: dict[str, str] = {}
    if bdir.is_dir():
        for path in bdir.glob("*.json"):
            if not HASH_RE.fullmatch(path.stem):
                continue
            try:
                hid, _, _ = read_build_metadata(path)
                history_to_store[hid] = path.stem
            except (OSError, ValueError):
                continue
    items: list[dict[str, Any]] = []
    for row in all_rows:
        hid = str(row.get("history_id") or "")
        items.append(
            {
                **row,
                "store_id": history_to_store.get(hid, ""),
            }
        )
    return {"total": len(items), "questions": items}


@lru_cache(maxsize=32)
def cached_persisted_units(path_str: str, mtime_ns: int, size: int) -> tuple[dict[str, Any], ...]:
    """Read and cache persisted memory units from a history build JSON file."""
    del mtime_ns, size
    doc = json.loads(Path(path_str).read_text(encoding="utf-8"))
    units = doc.get("persisted_units")
    if not isinstance(units, list):
        return ()
    return tuple(u for u in units if isinstance(u, dict))


def _unit_search_blob(unit: Mapping[str, Any]) -> str:
    parts = [
        str(unit.get("id") or ""),
        str(unit.get("content") or ""),
        str(unit.get("l0_abstract") or ""),
        str(unit.get("l1_overview") or ""),
        str(unit.get("tier") or ""),
        " ".join(str(tag) for tag in (unit.get("tags") or ())),
    ]
    return " ".join(parts).casefold()


def record_list(units: list[dict[str, Any]], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Filter and paginate offline memory units."""
    tier = str(payload.get("tier") or "").strip()
    query = str(payload.get("query") or "").strip().casefold()
    limit = payload.get("limit", _PAGE_DEFAULT)
    offset = payload.get("offset", 0)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _PAGE_MAX:
        raise ValueError(f"limit 必须是 1 至 {_PAGE_MAX} 的整数")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须是非负整数")
    filtered = units
    if tier:
        filtered = [u for u in filtered if str(u.get("tier") or "") == tier]
    if query:
        filtered = [u for u in filtered if query in _unit_search_blob(u)]
    total = len(filtered)
    page = filtered[offset : offset + limit]
    return {"total": total, "offset": offset, "limit": limit, "items": page}


def questions_response(
    folder: Path,
    history_id: str,
    unit_ids: set[str] | frozenset[str],
    unit_count: int,
) -> dict[str, Any]:
    """Build per-history questions payload annotated with persisted unit availability."""
    _, by_history = report_questions_data(folder)
    rows = by_history.get(history_id, ())
    items: list[dict[str, Any]] = []
    for row in rows:
        recalled = row.get("recalled_unit_ids") or []
        present = [uid for uid in recalled if uid in unit_ids]
        items.append({**row, "present_unit_ids": present})
    return {
        "history_id": history_id,
        "unit_count": unit_count,
        "total": len(items),
        "items": items,
    }


def _trim_incomplete_utf8_tail(data: bytes) -> bytes:
    for idx in range(1, min(4, len(data)) + 1):
        byte = data[-idx]
        if byte & 0x80 == 0:
            return data
        if byte & 0xC0 == 0xC0:
            expected = 2 if (byte & 0xE0) == 0xC0 else (3 if (byte & 0xF0) == 0xE0 else 4)
            return data if idx >= expected else data[:-idx]
    return data


def _align_utf8_boundary(stream: Any, offset: int, size: int) -> int:
    if offset >= size:
        return offset
    for _ in range(3):
        stream.seek(offset)
        byte = stream.read(1)
        if not offset or not byte or (byte[0] & 0xC0) != 0x80:
            break
        offset -= 1
    return offset


def log_page(folder: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Serve bounded UTF-8 safe byte slices of ``execution.log``."""
    allowed = {"before", "after", "file"}
    if set(params) - allowed or ("before" in params and "after" in params):
        raise ValueError("日志游标无效")
    before = int(params["before"]) if "before" in params else None
    after = int(params["after"]) if "after" in params else None
    bad_before = before is not None and before < 0
    bad_after = after is not None and after < 0
    if bad_before or bad_after:
        raise ValueError("日志游标超出范围")
    task_active = False
    try:
        t_doc = json.loads((Path(folder) / "task.json").read_text(encoding="utf-8"))
        task_active = t_doc.get("status") in {"running", "queued"}
    except (OSError, ValueError):
        task_active = False
    with (Path(folder) / "execution.log").open("rb") as stream:
        stat = os.fstat(stream.fileno())
        size, file_id = stat.st_size, f"{stat.st_dev}:{stat.st_ino}"
        if params.get("file") != file_id:
            before = after = None
        if after is not None and after <= size:
            start, end = after, min(after + LOG_BYTES, size)
        else:
            end = min(size, before) if before is not None else size
            start = max(0, end - LOG_BYTES)
        start = _align_utf8_boundary(stream, start, size)
        end = _align_utf8_boundary(stream, end, size)
        stream.seek(start)
        data = stream.read(max(0, end - start))
        if end == size and task_active:
            data = _trim_incomplete_utf8_tail(data)
    return {
        "start": start,
        "end": start + len(data),
        "text": data.decode("utf-8", errors="replace"),
        "size": size,
        "file_id": file_id,
        "task_active": task_active,
    }
