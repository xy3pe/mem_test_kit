"""Fast cached readers for canonical history-build JSON metadata and persisted units."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.engine.lifecycle.store_lifecycle import allocation_from_mapping

HASH_RE = re.compile(r"^[a-f0-9]{64}$")
_FAST_PREFIX_THRESHOLD_BYTES = 128 * 1024
_PREFIX_READ_BYTES = 16 * 1024
_TAIL_READ_BYTES = 64 * 1024
_HISTORY_ID_RE = re.compile(rb'"history_id"\s*:\s*"((?:\\.|[^"\\])*)"')
_SOURCE_ID_RE = re.compile(rb'"source_id"\s*:\s*"((?:\\.|[^"\\])*)"')
_SAMPLE_ID_RE = re.compile(rb'"sample_id"\s*:\s*(\d+)')
_UNIT_COUNT_RE = re.compile(rb'"persisted_unit_count"\s*:\s*(\d+)')


def build_dir(folder: Path) -> Path:
    """Return canonical history-builds artifact directory for a task folder."""
    return Path(folder) / "run" / "artifacts" / "canonical" / "history-builds"


def _extract_allocation_raw(doc: Mapping[str, Any]) -> Any:
    return doc.get("allocation") or doc.get("memory_store_allocation")


def read_build_metadata(path: Path) -> tuple[str, dict[str, Any], Any]:
    """Read history_id, summary payload, and optional MemoryStoreAllocation from a build JSON."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    history_id = str(doc.get("history_id") or path.stem)
    alloc_raw = _extract_allocation_raw(doc)
    allocation = allocation_from_mapping(alloc_raw) if isinstance(alloc_raw, Mapping) else None
    return history_id, doc, allocation


def _extract_json_object_field(
    buf: bytes, field_name: bytes, *, last: bool = False
) -> dict[str, Any] | None:
    token = b'"' + field_name + b'"'
    idx = buf.rfind(token) if last else buf.find(token)
    if idx < 0:
        return None
    brace = buf.find(b"{", idx + len(token))
    if brace < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(buf[brace:].decode("utf-8", errors="ignore"))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _scan_units_array_bytes(stream: Any, start_chunk: bytes) -> int:
    depth = 0
    in_str = False
    escape = False
    units = 0
    data = start_chunk
    while True:
        for byte in data:
            if escape:
                escape = False
            elif byte == 92 and in_str:  # '\\'
                escape = True
            elif byte == 34:  # '"'
                in_str = not in_str
            elif not in_str:
                if byte == 123:  # '{'
                    if depth == 0:
                        units += 1
                    depth += 1
                elif byte == 125 and depth > 0:  # '}'
                    depth -= 1
                elif byte == 93 and depth == 0:  # ']'
                    return units
        data = stream.read(256 * 1024)
        if not data:
            return units


def _fast_count_units(path: Path, head: bytes, tail: bytes) -> int:
    for chunk in (head, tail):
        match = _UNIT_COUNT_RE.search(chunk)
        if match:
            return int(match.group(1))
    marker = b'"persisted_units"'
    tail_buf = b""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(256 * 1024)
            if not chunk:
                return 0
            data = tail_buf + chunk
            found = data.find(marker)
            if found < 0:
                tail_buf = data[-len(marker) :]
                continue
            bracket = data.find(b"[", found + len(marker))
            if bracket < 0:
                tail_buf = data[found:]
                continue
            return _scan_units_array_bytes(handle, data[bracket + 1 :])


def _parse_large_build_summary(path: Path, size: int) -> dict[str, Any] | None:
    with path.open("rb") as handle:
        head = handle.read(_PREFIX_READ_BYTES)
        tail = b""
        if size > _PREFIX_READ_BYTES:
            handle.seek(max(0, size - _TAIL_READ_BYTES))
            tail = handle.read(_TAIL_READ_BYTES)
    hid_m = _HISTORY_ID_RE.search(head) or _HISTORY_ID_RE.search(tail)
    if not hid_m:
        return None
    try:
        history_id = json.loads(b'"' + hid_m.group(1) + b'"')
    except ValueError:
        return None
    src_m = _SOURCE_ID_RE.search(tail) or _SOURCE_ID_RE.search(head)
    source_id = ""
    if src_m:
        try:
            source_id = str(json.loads(b'"' + src_m.group(1) + b'"'))
        except ValueError:
            source_id = ""
    sample_m = _SAMPLE_ID_RE.search(tail) or _SAMPLE_ID_RE.search(head)
    sample_id = int(sample_m.group(1)) if sample_m else None
    alloc_raw = (
        _extract_json_object_field(head, b"allocation")
        or _extract_json_object_field(head, b"memory_store_allocation")
        or _extract_json_object_field(tail, b"allocation", last=True)
        or _extract_json_object_field(tail, b"memory_store_allocation", last=True)
    )
    allocation = allocation_from_mapping(alloc_raw) if isinstance(alloc_raw, Mapping) else None
    unit_count = _fast_count_units(path, head, tail)
    return {
        "history_id": str(history_id),
        "source_id": source_id,
        "sample_id": sample_id,
        "has_allocation": allocation is not None,
        "scope": asdict(allocation.scope) if allocation is not None else None,
        "unit_count": unit_count,
    }


@lru_cache(maxsize=2048)
def _cached_build_summary(path_str: str, mtime_ns: int, size: int) -> dict[str, Any] | None:
    del mtime_ns
    path = Path(path_str)
    if size > _FAST_PREFIX_THRESHOLD_BYTES:
        fast = _parse_large_build_summary(path, size)
        if fast is not None:
            return fast
    try:
        history_id, doc, allocation = read_build_metadata(path)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    units = doc.get("persisted_units")
    unit_count = int(
        doc.get("persisted_unit_count") or (len(units) if isinstance(units, list) else 0)
    )
    raw_sample = doc.get("sample_id")
    sample_id = (
        int(raw_sample)
        if isinstance(raw_sample, int) and not isinstance(raw_sample, bool)
        else None
    )
    return {
        "history_id": history_id,
        "source_id": str(doc.get("source_id") or ""),
        "sample_id": sample_id,
        "has_allocation": allocation is not None,
        "scope": asdict(allocation.scope) if allocation is not None else None,
        "unit_count": unit_count,
    }


def read_build_summary(path: Path) -> dict[str, Any] | None:
    """Return cached lightweight summary metadata for one history build JSON file."""
    try:
        st = path.stat()
    except OSError:
        return None
    return _cached_build_summary(str(path.resolve()), st.st_mtime_ns, st.st_size)


@lru_cache(maxsize=32)
def cached_persisted_units(path_str: str, mtime_ns: int, size: int) -> tuple[dict[str, Any], ...]:
    """Read and cache persisted memory units from a history build JSON file."""
    del mtime_ns, size
    doc = json.loads(Path(path_str).read_text(encoding="utf-8"))
    units = doc.get("persisted_units")
    if not isinstance(units, list):
        return ()
    return tuple(u for u in units if isinstance(u, dict))


__all__ = [
    "HASH_RE",
    "build_dir",
    "cached_persisted_units",
    "read_build_metadata",
    "read_build_summary",
]
