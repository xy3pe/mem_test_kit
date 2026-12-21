"""Fast cached readers for canonical history-build JSON metadata and persisted units."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError
from typing_extensions import TypedDict

from mem_eval.engine.launcher.manifest import query_result_path
from mem_eval.engine.lifecycle.store_lifecycle import allocation_from_mapping

HASH_RE = re.compile(r"^[a-f0-9]{64}$")
_FAST_PREFIX_THRESHOLD_BYTES = 128 * 1024
_PREFIX_READ_BYTES = 16 * 1024
_FULL_CTX_CONTENT_CHARS = 800


class _Unit(TypedDict):
    """Only array membership matters for legacy builds. Ignore all unit fields."""


class _Build(TypedDict, total=False):
    history_id: str
    source_id: str
    sample_id: int
    persisted_unit_count: int
    persisted_units: list[_Unit]
    allocation: dict[str, Any] | None
    memory_store_allocation: dict[str, Any] | None


_BUILD = TypeAdapter(_Build)


def resolve_run_dir(folder: Path) -> Path:
    """Return ``<folder>/run`` for console tasks, or ``folder`` for direct daily run dirs."""
    base = Path(folder)
    nested = base / "run"
    return nested if nested.is_dir() else base


def build_dir(folder: Path) -> Path:
    """Return canonical history-builds artifact directory for a task or daily run folder."""
    return resolve_run_dir(folder) / "artifacts" / "canonical" / "history-builds"


def _extract_allocation_raw(doc: Mapping[str, Any]) -> Any:
    return doc.get("allocation") or doc.get("memory_store_allocation")


def read_build_metadata(path: Path) -> tuple[str, dict[str, Any], Any]:
    """Read history_id, summary payload, and optional MemoryStoreAllocation from a build JSON."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    history_id = str(doc.get("history_id") or path.stem)
    alloc_raw = _extract_allocation_raw(doc)
    allocation = allocation_from_mapping(alloc_raw) if isinstance(alloc_raw, Mapping) else None
    return history_id, doc, allocation


def _large_build_metadata(path: Path) -> Mapping[str, Any]:
    """New compact builds put the complete metadata before the first large mapping."""
    with path.open("rb") as stream:
        prefix, separator, _ = stream.read(_PREFIX_READ_BYTES).partition(b',"key2ids":')
        if separator and b'"persisted_unit_count":' in prefix:
            try:
                head = json.loads(prefix + b"}")
            except ValueError:
                head = None
            if isinstance(head, dict) and "allocation" in head and "persisted_unit_count" in head:
                return head
        # Legacy/pretty-printed JSON has no fixed field order. Use the native JSON
        # parser to skip observer traces and nested unit bodies without Python byte loops.
        stream.seek(0)
        data = stream.read()
        try:
            return _BUILD.validate_json(data, strict=True)
        except ValidationError:
            return json.loads(data)


@lru_cache(maxsize=2048)
def _cached_build_summary(path_str: str, mtime_ns: int, size: int) -> dict[str, Any] | None:
    del mtime_ns
    path = Path(path_str)
    try:
        doc = (
            _large_build_metadata(path)
            if size > _FAST_PREFIX_THRESHOLD_BYTES
            else json.loads(path.read_bytes())
        )
        if not isinstance(doc, Mapping):
            return None
        raw = _extract_allocation_raw(doc)
        allocation = allocation_from_mapping(raw) if isinstance(raw, Mapping) else None
        units = doc.get("persisted_units")
        unit_count = (
            len(units) if isinstance(units, list) else int(doc.get("persisted_unit_count") or 0)
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    raw_sample = doc.get("sample_id")
    sample_id = (
        int(raw_sample)
        if isinstance(raw_sample, int) and not isinstance(raw_sample, bool)
        else None
    )
    return {
        "history_id": str(doc.get("history_id") or path.stem),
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


@lru_cache(maxsize=2048)
def _cached_full_contexts(result_str: str, mtime_ns: int, size: int) -> tuple[dict[str, Any], ...]:
    del mtime_ns, size
    try:
        payload = json.loads(Path(result_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(payload, Mapping):
        return ()
    raw = payload.get("retrieved_contexts")
    if not isinstance(raw, list):
        return ()
    out: list[dict[str, Any]] = []
    for idx, ctx in enumerate(raw, start=1):
        if not isinstance(ctx, Mapping):
            continue
        out.append(
            {
                "rank": ctx.get("rank") if ctx.get("rank") is not None else idx,
                "unit_id": str(ctx.get("unit_id") or ""),
                "score": ctx.get("score"),
                "timestamp": str(ctx.get("timestamp") or ""),
                "speaker": str(ctx.get("speaker") or ""),
                "content": str(ctx.get("content") or ""),
            }
        )
    return tuple(out)


def full_retrieved_contexts(
    run_root: Path, row: Mapping[str, Any], *, max_content_chars: int = _FULL_CTX_CONTENT_CHARS
) -> list[dict[str, Any]] | None:
    """Load un-truncated Top-K contexts from ``query-results/`` preserving report gold flags."""
    qid = str(row.get("query_id") or "").strip()
    if not qid:
        return None
    result_path = run_root / "artifacts" / query_result_path(qid)
    try:
        st = result_path.stat()
    except OSError:
        return None
    full = _cached_full_contexts(str(result_path.resolve()), st.st_mtime_ns, st.st_size)
    if not full:
        return None
    raw_k = row.get("top_k")
    top_k = raw_k if isinstance(raw_k, int) and not isinstance(raw_k, bool) and raw_k > 0 else None
    sliced = full[:top_k] if top_k is not None else full
    report_ctxs = row.get("retrieved_contexts")
    gold_ids: set[str] = set()
    gold_ranks: set[int] = set()
    if isinstance(report_ctxs, list):
        for rctx in report_ctxs:
            if not isinstance(rctx, Mapping) or not rctx.get("is_gold"):
                continue
            uid = str(rctx.get("unit_id") or "")
            if uid:
                gold_ids.add(uid)
            rk = rctx.get("rank")
            if isinstance(rk, int) and not isinstance(rk, bool):
                gold_ranks.add(rk)
    merged: list[dict[str, Any]] = []
    for ctx in sliced:
        uid = str(ctx.get("unit_id") or "")
        rk = ctx.get("rank")
        is_gold = (uid in gold_ids) or (isinstance(rk, int) and rk in gold_ranks)
        content = str(ctx.get("content") or "")
        if max_content_chars > 0:
            content = content[:max_content_chars]
        merged.append({**ctx, "content": content, "is_gold": is_gold})
    return merged


__all__ = [
    "HASH_RE",
    "build_dir",
    "cached_persisted_units",
    "full_retrieved_contexts",
    "read_build_metadata",
    "read_build_summary",
    "resolve_run_dir",
]
