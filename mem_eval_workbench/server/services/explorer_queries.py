"""Offline memory snapshot, question index, and execution log pagination readers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.engine.launcher.manifest import query_result_path
from mem_eval_workbench.server.services.explorer_builds import (
    HASH_RE,
    build_dir,
    cached_persisted_units,
    read_build_metadata,
    read_build_summary,
    resolve_run_dir,
)
from mem_eval_workbench.server.services.explorer_live import (
    canonical_dir,
    dir_signature,
    live_question_rows,
    task_primary_cutoff,
)

LOG_BYTES = 64 * 1024
_PAGE_DEFAULT = 20
_PAGE_MAX = 100
_FULL_CTX_CONTENT_CHARS = 800


def _resolve_log_path(folder: Path) -> Path | None:
    base = Path(folder)
    exec_log = base / "execution.log"
    if exec_log.is_file():
        return exec_log
    if not (base / "task.json").is_file():
        trigger_log = base.parent / "daily-trigger.log"
        if trigger_log.is_file():
            return trigger_log
    return None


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


def _question_passed(row: Mapping[str, Any]) -> bool:
    if isinstance(row.get("passed"), bool):
        return bool(row["passed"])
    score = row.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        return float(score) >= 0.5
    return False


def _format_index_range(indices: list[int]) -> str:
    if not indices:
        return ""
    ordered = sorted(set(indices))
    if len(ordered) == 1:
        return f"#{ordered[0]}"
    if ordered[-1] - ordered[0] + 1 == len(ordered):
        return f"#{ordered[0]}–#{ordered[-1]}"
    head = ", ".join(f"#{i}" for i in ordered[:3])
    return f"{head}…" if len(ordered) > 3 else head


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
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, Mapping):
            continue
        row = dict(item)
        row.setdefault("index", idx)
        all_rows.append(row)
        hid = str(row.get("history_id") or "")
        if hid:
            by_history.setdefault(hid, []).append(row)
    return tuple(all_rows), {k: tuple(v) for k, v in by_history.items()}


def task_question_rows(
    folder: Path,
) -> tuple[tuple[dict[str, Any], ...], dict[str, tuple[dict[str, Any], ...]]]:
    """Return question rows from the final report, or live query results while it is absent."""
    report_path = resolve_run_dir(folder) / "daily_eval_report.json"
    try:
        st = report_path.stat()
    except OSError:
        return live_question_rows(folder, task_primary_cutoff(folder))
    try:
        return _cached_report_questions(str(report_path.resolve()), st.st_mtime_ns, st.st_size)
    except (OSError, ValueError):
        return (), {}


def _build_store_entries(
    folder: Path,
    by_history: Mapping[str, tuple[dict[str, Any], ...]],
    *,
    history_filter: str | None = None,
) -> list[dict[str, Any]]:
    bdir = build_dir(folder)
    stores: list[dict[str, Any]] = []
    if not bdir.is_dir():
        return stores
    for idx, path in enumerate(sorted(bdir.glob("*.json")), start=1):
        if not HASH_RE.fullmatch(path.stem):
            continue
        summary = read_build_summary(path)
        if summary is None:
            continue
        history_id = summary["history_id"]
        if history_filter and history_id != history_filter:
            continue
        qrows = by_history.get(history_id, ())
        report_indices = [int(q.get("index") or 0) for q in qrows if q.get("index")]
        failed_rows = [q for q in qrows if not _question_passed(q)]
        failed_indices = [int(q.get("index") or 0) for q in failed_rows if q.get("index")]
        source_id = summary["source_id"] or (
            str(qrows[0].get("source_id") or qrows[0].get("dataset") or "") if qrows else ""
        )
        ds_label = DATASET_LABELS.get(source_id, source_id or "未分类")
        first_q = failed_rows[0] if failed_rows else (qrows[0] if qrows else None)
        first_diag = first_q.get("diagnosis") if isinstance(first_q, Mapping) else None
        diag_label = str(first_diag.get("label") or "") if isinstance(first_diag, Mapping) else ""
        sample_num = summary["sample_id"] if summary["sample_id"] is not None else idx
        stores.append(
            {
                "id": path.stem,
                "name": history_id,
                "history_id": history_id,
                "sample": sample_num,
                "dataset": source_id,
                "source_id": source_id,
                "dataset_label": ds_label,
                "has_allocation": summary["has_allocation"],
                "scope": summary["scope"],
                "question_count": len(qrows),
                "failed_count": len(failed_rows),
                "unit_count": summary["unit_count"],
                "report_indices": report_indices,
                "report_index_range": _format_index_range(report_indices),
                "failed_indices": failed_indices,
                "sample_question": str(first_q.get("question") or "")[:160] if first_q else "",
                "sample_query_id": str(first_q.get("query_id") or "") if first_q else "",
                "sample_diagnosis": diag_label,
            }
        )
    return stores


def store_catalog(folder: Path, *, history: str | None = None) -> dict[str, Any]:
    """List available history build stores and summary metrics for a task."""
    _, by_history = task_question_rows(folder)
    stores = _build_store_entries(folder, by_history, history_filter=history)
    return {
        "stores": stores,
        "has_logs": _resolve_log_path(folder) is not None,
    }


def _compact_question_item(
    row: Mapping[str, Any],
    store_by_hid: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    hid = str(row.get("history_id") or "")
    store = store_by_hid.get(hid)
    ds = str(
        row.get("source_id") or row.get("dataset") or (store["dataset"] if store else "") or ""
    )
    passed = _question_passed(row)
    diag = row["diagnosis"] if isinstance(row.get("diagnosis"), Mapping) else {}
    return {
        "index": int(row.get("index") or 0),
        "query_id": str(row.get("query_id") or ""),
        "history_id": hid,
        "store_id": str(store["id"]) if store else "",
        "sample": store["sample"] if store else None,
        "has_snapshot": store is not None,
        "dataset": ds,
        "dataset_label": DATASET_LABELS.get(ds, ds or "未分类"),
        "question": str(row.get("question") or "")[:240],
        "passed": passed,
        "failed": not passed,
        "score": row.get("score"),
        "diagnosis_code": str(diag.get("code") or ""),
        "diagnosis_label": str(diag.get("label") or ""),
    }


def _summarize_datasets(
    items: list[dict[str, Any]],
    stores: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}

    def ensure(ds: str) -> dict[str, Any]:
        key = ds or "unknown"
        if key not in buckets:
            buckets[key] = {
                "dataset": key,
                "dataset_label": DATASET_LABELS.get(key, key if ds else "未分类"),
                "question_count": 0,
                "failed_count": 0,
                "store_count": 0,
                "failed_store_count": 0,
            }
        return buckets[key]

    for item in items:
        b = ensure(item["dataset"])
        b["question_count"] += 1
        if item["failed"]:
            b["failed_count"] += 1
    for st in stores:
        b = ensure(st["dataset"])
        b["store_count"] += 1
        if st["failed_count"] > 0:
            b["failed_store_count"] += 1
    return sorted(buckets.values(), key=lambda x: (-x["question_count"], x["dataset"]))


@lru_cache(maxsize=64)
def _cached_task_questions_catalog(
    folder_str: str,
    report_sig: tuple[int, int] | None,
    build_dir_sig: tuple[int, int] | None,
    live_sig: tuple[int, int] | None,
    has_html: bool,
) -> dict[str, Any]:
    del report_sig, build_dir_sig
    folder = Path(folder_str)
    all_rows, by_history = task_question_rows(folder)
    stores = _build_store_entries(folder, by_history)
    store_by_hid = {s["history_id"]: s for s in stores}
    items = [_compact_question_item(row, store_by_hid) for row in all_rows]
    datasets = _summarize_datasets(items, stores)
    has_report = (resolve_run_dir(folder) / "daily_eval_report.json").is_file()
    return {
        "has_report": has_report,
        "has_report_html": has_html,
        "live": live_sig is not None,
        "total": len(items),
        "stores": stores,
        "items": items,
        "questions": items,
        "datasets": datasets,
    }


def task_questions_catalog(folder: Path) -> dict[str, Any]:
    """Return compact task-wide stores, question index, and dataset counts for the Inspector UI."""
    root = Path(folder).resolve()
    run_root = resolve_run_dir(root)
    report_path = run_root / "daily_eval_report.json"
    try:
        rst = report_path.stat()
        report_sig: tuple[int, int] | None = (rst.st_mtime_ns, rst.st_size)
    except OSError:
        report_sig = None
    bdir = build_dir(root)
    try:
        bst = bdir.stat()
        build_sig: tuple[int, int] | None = (bst.st_mtime_ns, len(list(bdir.glob("*.json"))))
    except OSError:
        build_sig = None
    live_sig = None if report_sig else dir_signature(canonical_dir(root, "query-results"))
    has_html = (run_root / "daily_eval_report.html").is_file()
    return _cached_task_questions_catalog(str(root), report_sig, build_sig, live_sig, has_html)


def _unit_search_blob(unit: Mapping[str, Any]) -> str:
    parts: list[str] = [
        str(unit.get("id") or ""),
        str(unit.get("content") or ""),
        str(unit.get("l0_abstract") or ""),
        str(unit.get("l1_overview") or ""),
        str(unit.get("tier") or ""),
        " ".join(str(tag) for tag in (unit.get("tags") or ())),
    ]
    layers = unit.get("layers")
    if isinstance(layers, Mapping):
        for val in layers.values():
            if val:
                parts.append(str(val))
    segments = unit.get("segments")
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, Mapping) and seg.get("content"):
                parts.append(str(seg["content"]))
            elif isinstance(seg, str) and seg:
                parts.append(seg)
    temporal = unit.get("temporal")
    if isinstance(temporal, Mapping):
        for val in temporal.values():
            if val:
                parts.append(str(val))
    return " ".join(parts).casefold()


def _extract_tier_filter(payload: Mapping[str, Any]) -> str:
    direct = str(payload.get("tier") or "").strip()
    if direct:
        return direct
    raw_filters = payload.get("filters")
    items = raw_filters if isinstance(raw_filters, list) else ([raw_filters] if raw_filters else [])
    for item in items:
        if not isinstance(item, Mapping):
            continue
        op = str(item.get("op") or "eq").strip().lower()
        if str(item.get("field") or "").strip() == "tier" and op == "eq":
            val = str(item.get("value") or "").strip()
            if val:
                return val
    return ""


def record_list(units: list[dict[str, Any]], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Filter and paginate offline memory units with per-tier counts."""
    tier = _extract_tier_filter(payload)
    tokens = str(payload.get("query") or "").strip().casefold().split()
    limit = payload.get("limit", _PAGE_DEFAULT)
    offset = payload.get("offset", 0)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _PAGE_MAX:
        raise ValueError(f"limit 必须是 1 至 {_PAGE_MAX} 的整数")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须是非负整数")
    tier_counts: dict[str, int] = {"": len(units)}
    for unit in units:
        t_val = str(unit.get("tier") or "")
        if t_val:
            tier_counts[t_val] = tier_counts.get(t_val, 0) + 1
    filtered = units
    if tier:
        filtered = [u for u in filtered if str(u.get("tier") or "") == tier]
    if tokens:
        filtered = [u for u in filtered if all(tok in _unit_search_blob(u) for tok in tokens)]
    total = len(filtered)
    page = filtered[offset : offset + limit]
    return {
        "total": total,
        "count": total,
        "total_count": len(units),
        "offset": offset,
        "limit": limit,
        "items": page,
        "tier_counts": tier_counts,
    }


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
                "content": str(ctx.get("content") or "")[:_FULL_CTX_CONTENT_CHARS],
            }
        )
    return tuple(out)


def _full_retrieved_contexts(run_root: Path, row: Mapping[str, Any]) -> list[dict[str, Any]] | None:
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
        merged.append({**ctx, "is_gold": is_gold})
    return merged


def questions_response(
    folder: Path,
    history_id: str,
    unit_ids: set[str] | frozenset[str],
    unit_count: int,
) -> dict[str, Any]:
    """Build per-history questions payload annotated with persisted unit availability."""
    run_root = resolve_run_dir(folder)
    _, by_history = task_question_rows(folder)
    rows = by_history.get(history_id, ())
    items: list[dict[str, Any]] = []
    failed_count = 0
    for row in rows:
        passed = _question_passed(row)
        if not passed:
            failed_count += 1
        full_ctxs = _full_retrieved_contexts(run_root, row)
        ctxs = full_ctxs if full_ctxs is not None else row.get("retrieved_contexts")
        enriched_ctxs = []
        if isinstance(ctxs, list):
            for ctx in ctxs:
                if isinstance(ctx, Mapping):
                    uid = str(ctx.get("unit_id") or "")
                    enriched_ctxs.append(
                        {**ctx, "exists_in_snapshot": bool(uid and uid in unit_ids)}
                    )
        recalled = (
            [str(c.get("unit_id") or "") for c in enriched_ctxs if c.get("unit_id")]
            if enriched_ctxs
            else (row.get("recalled_unit_ids") or [])
        )
        present = [uid for uid in recalled if uid in unit_ids]
        item = {
            **row,
            "passed": passed,
            "failed": not passed,
            "present_unit_ids": present,
        }
        if isinstance(ctxs, list):
            item["retrieved_contexts"] = enriched_ctxs
        items.append(item)
    return {
        "has_report": (run_root / "daily_eval_report.json").is_file(),
        "history_id": history_id,
        "unit_count": unit_count,
        "snapshot_unit_count": unit_count,
        "count": len(items),
        "failed_count": failed_count,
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
    log_path = _resolve_log_path(folder)
    if log_path is None:
        raise FileNotFoundError("暂无执行日志")
    with log_path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        size = stat.st_size
        file_id = f"{stat.st_dev}:{stat.st_ino}"
        expected = params.get("file")
        if expected and expected != file_id:
            before = None
            after = None
        if before is not None:
            end = min(before, size)
            start = _align_utf8_boundary(stream, max(0, end - LOG_BYTES), size)
        elif after is not None:
            start = min(after, size)
            end = min(size, start + LOG_BYTES)
        else:
            end = size
            start = _align_utf8_boundary(stream, max(0, end - LOG_BYTES), size)
        stream.seek(start)
        raw = stream.read(max(0, end - start))
        if end < size:
            raw = _trim_incomplete_utf8_tail(raw)
            end = start + len(raw)
        return {
            "text": raw.decode("utf-8", errors="replace"),
            "start": start,
            "end": end,
            "size": size,
            "has_earlier": start > 0,
            "file_id": file_id,
            "active": task_active,
        }


__all__ = [
    "DATASET_LABELS",
    "HASH_RE",
    "LOG_BYTES",
    "build_dir",
    "cached_persisted_units",
    "log_page",
    "questions_response",
    "read_build_metadata",
    "record_list",
    "store_catalog",
    "task_question_rows",
    "task_questions_catalog",
]
