"""Incremental live cache-hit aggregation and queued target placeholders for active runs."""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval_workbench.reporting.migrations import is_smoke_run
from mem_eval_workbench.server.services.report_projection import parse_target_dir_identity

_FILE_CACHE_MAX_ENTRIES = 4096
_DIR_TTL_DEFAULT_SECONDS = 5.0


@dataclass
class _FileCursor:
    mtime_ns: int
    size: int
    offset: int
    llm_hits: int
    llm_total: int
    emb_hits: int
    emb_total: int


@dataclass
class _DirSnapshot:
    expires_at: float
    stats: dict[str, Any]


_CACHE_LOCK = threading.Lock()
_FILE_CURSORS: OrderedDict[str, _FileCursor] = OrderedDict()
_DIR_SNAPSHOTS: OrderedDict[str, _DirSnapshot] = OrderedDict()


def clear_live_cache_reader() -> None:
    """Reset in-memory incremental cache cursors (intended for tests)."""
    with _CACHE_LOCK:
        _FILE_CURSORS.clear()
        _DIR_SNAPSHOTS.clear()


def _parse_chunk_lines(raw: bytes) -> tuple[int, int, int, int, int]:
    """Parse complete newline-terminated JSONL rows and return consumed byte count."""
    last_nl = raw.rfind(b"\n")
    if last_nl < 0:
        return 0, 0, 0, 0, 0
    consumed = last_nl + 1
    lh = lt = eh = et = 0
    for line in raw[:consumed].splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(row, dict):
            continue
        lookups = int(row.get("lookups") or 0)
        if lookups <= 0:
            continue
        hits = int(row.get("hits") or 0)
        if row.get("stage") == "embedding":
            eh += hits
            et += lookups
        else:
            lh += hits
            lt += lookups
    return consumed, lh, lt, eh, et


def _read_file_counts_incremental(path: Path) -> tuple[int, int, int, int]:
    try:
        st = path.stat()
    except OSError:
        return 0, 0, 0, 0
    key = str(path)
    with _CACHE_LOCK:
        prev = _FILE_CURSORS.get(key)
        if prev is not None and prev.mtime_ns == st.st_mtime_ns and prev.size == st.st_size:
            _FILE_CURSORS.move_to_end(key)
            return prev.llm_hits, prev.llm_total, prev.emb_hits, prev.emb_total

    start_offset = 0
    base_lh = base_lt = base_eh = base_et = 0
    if prev is not None and st.st_size >= prev.offset:
        start_offset = prev.offset
        base_lh, base_lt, base_eh, base_et = (
            prev.llm_hits,
            prev.llm_total,
            prev.emb_hits,
            prev.emb_total,
        )

    try:
        with path.open("rb") as handle:
            if start_offset:
                handle.seek(start_offset)
            chunk = handle.read()
    except OSError:
        return base_lh, base_lt, base_eh, base_et

    consumed, d_lh, d_lt, d_eh, d_et = _parse_chunk_lines(chunk)
    cursor = _FileCursor(
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
        offset=start_offset + consumed,
        llm_hits=base_lh + d_lh,
        llm_total=base_lt + d_lt,
        emb_hits=base_eh + d_eh,
        emb_total=base_et + d_et,
    )
    with _CACHE_LOCK:
        _FILE_CURSORS[key] = cursor
        _FILE_CURSORS.move_to_end(key)
        while len(_FILE_CURSORS) > _FILE_CACHE_MAX_ENTRIES:
            _FILE_CURSORS.popitem(last=False)
    return cursor.llm_hits, cursor.llm_total, cursor.emb_hits, cursor.emb_total


def _iter_cache_event_files(target_dir: Path) -> list[Path]:
    files: list[Path] = []
    direct = target_dir / "cache-events.jsonl"
    if direct.is_file():
        files.append(direct)
    for rel_pattern in (
        "canonical-worker/*/*/cache-events.jsonl",
        "scores/*/*/cache-events.jsonl",
    ):
        files.extend(p for p in target_dir.glob(rel_pattern) if p.is_file())
    return files


def read_live_cache_stats(
    target_dir: Path,
    *,
    ttl_seconds: float = _DIR_TTL_DEFAULT_SECONDS,
) -> dict[str, Any]:
    """Read live LLM and embedding cache hit counters incrementally for one target dir."""
    root = Path(target_dir).resolve()
    key = str(root)
    now = time.monotonic()
    if ttl_seconds > 0:
        with _CACHE_LOCK:
            snap = _DIR_SNAPSHOTS.get(key)
            if snap is not None and snap.expires_at > now:
                _DIR_SNAPSHOTS.move_to_end(key)
                return {k: dict(v) for k, v in snap.stats.items()}

    lh = lt = eh = et = 0
    for event_file in _iter_cache_event_files(root):
        f_lh, f_lt, f_eh, f_et = _read_file_counts_incremental(event_file)
        lh += f_lh
        lt += f_lt
        eh += f_eh
        et += f_et

    stats: dict[str, Any] = {}
    if lt > 0:
        stats["llm"] = {"hits": lh, "total": lt, "hit_rate_percent": round(100.0 * lh / lt, 1)}
    if et > 0:
        stats["embedding"] = {
            "hits": eh,
            "total": et,
            "hit_rate_percent": round(100.0 * eh / et, 1),
        }
    if ttl_seconds > 0:
        with _CACHE_LOCK:
            _DIR_SNAPSHOTS[key] = _DirSnapshot(expires_at=now + ttl_seconds, stats=stats)
            _DIR_SNAPSHOTS.move_to_end(key)
            while len(_DIR_SNAPSHOTS) > 256:
                _DIR_SNAPSHOTS.popitem(last=False)
    return {k: dict(v) for k, v in stats.items()}


def _split_planned_target_id(raw_id: str) -> tuple[str, str, str]:
    subject_id, subject_name, config_group, _cutoff = parse_target_dir_identity(raw_id)
    text = str(raw_id or "").strip()
    return subject_id or text, subject_name, config_group


def _canonical_target_key(item_id: str, subject_id: str, config_group: str) -> tuple[str, str]:
    if subject_id and config_group:
        norm_group = (
            f"{subject_id}_{config_group}"
            if subject_id in {"resurface", "mnemotree"} and config_group.startswith("default_")
            else config_group
        )
        return subject_id, norm_group
    sid, _, cfg = _split_planned_target_id(item_id)
    return sid, cfg


def _make_queued_target(
    raw_id: str,
    *,
    batch_id: str,
    suite_meta: Mapping[str, Any] | None = None,
    placeholder_status: str = "queued",
) -> dict[str, Any]:
    meta = suite_meta if isinstance(suite_meta, Mapping) else {}
    subject_id, subject_name, config_group, cutoff = parse_target_dir_identity(raw_id)
    if not subject_id:
        subject_id = str(raw_id or "").strip()
    run_name = f"{subject_id}__{config_group}" if config_group else raw_id
    raw_sut = meta.get("sut_source")
    is_agent_mem = subject_id == "agent_memory"
    sut_src: Mapping[str, Any] = raw_sut if is_agent_mem and isinstance(raw_sut, Mapping) else {}
    meta_repo = meta.get("sut_repo") if is_agent_mem else ""
    meta_ref = meta.get("sut_ref") if is_agent_mem else ""
    meta_mr = meta.get("sut_mr") if is_agent_mem else ""
    return {
        "id": run_name,
        "name": subject_name,
        "run_name": run_name,
        "batch_id": batch_id,
        "run_dir": f"{batch_id}/{run_name}" if batch_id else run_name,
        "target_id": raw_id,
        "subject_id": subject_id,
        "subject_name": subject_name,
        "config_group": config_group,
        "repository": str(sut_src.get("repo_url") or meta_repo or ""),
        "repo_label": str(sut_src.get("repo_label") or ""),
        "sut_ref": str(sut_src.get("ref") or meta_ref or ""),
        "sut_mr": str(sut_src.get("sut_mr") or meta_mr or ""),
        "commit": str(sut_src.get("short_commit") or sut_src.get("commit") or "")[:12],
        "selection_key": "",
        "cutoff": cutoff,
        "is_official_main": bool(meta.get("is_official_main", True)),
        "is_smoke": bool(meta.get("targeted"))
        or is_smoke_run(
            run_dir_name=run_name,
            selection_key="selection",
            planned_questions=meta.get("question_count"),
        ),
        "is_formal_daily": False,
        "profile_id": run_name,
        "status": placeholder_status,
        "state": placeholder_status,
        "is_running": False,
        "started_at": "",
        "finished_at": "",
        "elapsed_seconds": None,
        "has_report": False,
        "has_html": False,
        "has_md": False,
        "html_url": "",
        "json_url": "",
        "md_url": "",
        "score": None,
        "planned": None,
        "succeeded": None,
        "ret_p50_ms": None,
        "ret_p95_ms": None,
        "write_p50_ms": None,
        "e2e_p50_s": None,
        "progress": {},
        "jobs": {},
        "cache": {},
        "cache_summary": {},
    }


def merge_planned_queued_targets(
    existing: Sequence[dict[str, Any]],
    *,
    planned_ids: Sequence[str],
    batch_id: str,
    suite_meta: Mapping[str, Any] | None = None,
    placeholder_status: str = "queued",
) -> list[dict[str, Any]]:
    """Order targets by ``planned_ids`` and append placeholders for unstarted targets."""
    if not planned_ids:
        return list(existing)
    by_exact: dict[str, dict[str, Any]] = {}
    by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    for item in existing:
        for field in ("id", "run_name", "target_id", "profile_id"):
            val = str(item.get(field) or "").strip()
            if val:
                by_exact[val] = item
        pair = _canonical_target_key(
            str(item.get("target_id") or item.get("id") or ""),
            str(item.get("subject_id") or ""),
            str(item.get("config_group") or ""),
        )
        if pair[0] and pair[1]:
            by_pair[pair] = item

    ordered: list[dict[str, Any]] = []
    used_ids: set[int] = set()
    for raw_id in planned_ids:
        cleaned = str(raw_id or "").strip()
        if not cleaned:
            continue
        pair = _canonical_target_key(cleaned, "", "")
        canonical_name = f"{pair[0]}__{pair[1]}" if pair[0] and pair[1] else ""
        matched = by_exact.get(cleaned) or by_exact.get(canonical_name) or by_pair.get(pair)
        if matched is not None:
            if id(matched) not in used_ids:
                ordered.append(matched)
                used_ids.add(id(matched))
            continue
        ordered.append(
            _make_queued_target(
                cleaned,
                batch_id=batch_id,
                suite_meta=suite_meta,
                placeholder_status=placeholder_status,
            )
        )

    for item in existing:
        if id(item) not in used_ids:
            ordered.append(item)
    return ordered


def apply_index_status_to_placeholders(
    targets: Sequence[dict[str, Any]],
    index_by_dir: Mapping[str, Mapping[str, Any]],
) -> None:
    """Apply terminal status from ``daily-suite-index.json`` to unstarted target placeholders."""
    if not index_by_dir:
        return
    by_exact: dict[str, Mapping[str, Any]] = {}
    by_pair: dict[tuple[str, str], Mapping[str, Any]] = {}
    for key, row in index_by_dir.items():
        if not isinstance(row, Mapping):
            continue
        for raw in (key, row.get("output_dir"), row.get("target_id")):
            cleaned = str(raw or "").strip()
            if cleaned:
                by_exact[cleaned] = row
                pair = _canonical_target_key(cleaned, "", "")
                if pair[0] and pair[1]:
                    by_pair[pair] = row
    terminal = {"skipped_time_boxed", "time_boxed", "interrupted", "stopped", "failed"}
    for target in targets:
        if target.get("has_report") or target.get("status") not in {"queued", "incomplete"}:
            continue
        pair = _canonical_target_key(
            str(target.get("target_id") or target.get("id") or ""),
            str(target.get("subject_id") or ""),
            str(target.get("config_group") or ""),
        )
        matched = (
            by_exact.get(str(target.get("id") or ""))
            or by_exact.get(str(target.get("target_id") or ""))
            or by_pair.get(pair)
        )
        if not matched:
            continue
        idx_status = str(matched.get("status") or "").strip().lower()
        if idx_status in terminal:
            target["status"] = idx_status
            target["state"] = idx_status


__all__ = [
    "apply_index_status_to_placeholders",
    "clear_live_cache_reader",
    "merge_planned_queued_targets",
    "read_live_cache_stats",
]
