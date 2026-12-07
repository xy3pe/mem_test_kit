"""Bind the local Explorer to an evaluation task and its recorded storage allocation."""

import json
import mmap
import os
import re
import socket
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import httpx

from . import daily_console as tasks
from .memory_store_lifecycle import allocation_from_mapping
from ..sut.explorer_backends import BackendError, BackendViews


HASH = re.compile(r"[a-f0-9]{64}")
READS = {"list", "get", "search", "questions", "redis", "elasticsearch", "milvus", "backends"}
MCP_READS = READS - {"questions"}
LOG_BYTES = 64 * 1024

_DATASET_LABELS = {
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


def task_catalog(root, *, reports_root=None):
    rows = []
    for path in root.glob("*/task.json"):
        if not tasks.ID.fullmatch(path.parent.name):
            continue
        try:
            task = tasks.read_json(path)
            if not isinstance(task, dict):
                continue
            cfg = task.get("config") or {}
            if cfg.get("subject_id", "agent_memory") == "agent_memory" and task.get("status") != "draft":
                if task.get("status") in {"running", "queued"}:
                    try:
                        task = tasks.inspect_task(path.parent, reports_root=reports_root)
                        cfg = task.get("config") or cfg
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                resolved_src = task.get("sut_source_resolved") if isinstance(task.get("sut_source_resolved"), dict) else {}
                cfg_src = cfg.get("sut_source") if isinstance(cfg.get("sut_source"), dict) else {}
                commit = str(resolved_src.get("short_commit") or task.get("sut_revision") or "")[:12]
                sut_ref = str(resolved_src.get("ref") or cfg_src.get("ref") or "")
                rows.append({
                    "id": task["id"],
                    "name": cfg["name"],
                    "created": task["created"],
                    "started": task.get("started") or "",
                    "status": task.get("status", ""),
                    "daily_batch_id": str(task.get("daily_batch_id") or ""),
                    "trigger_source": str(task.get("trigger_source") or ""),
                    "daily_is_sweep": bool(task.get("daily_is_sweep", False)),
                    "cutoff": cfg.get("cutoff"),
                    "planned": task.get("planned"),
                    "completed": task.get("completed"),
                    "commit": commit,
                    "sut_ref": sut_ref,
                    "backend_mode": cfg.get("backend_mode", "external"),
                    "ephemeral_backend_destroyed": bool(task.get("ephemeral_backend_destroyed")),
                    "has_report": bool(task.get("has_report")) or (path.parent / "run/daily_eval_report.json").is_file(),
                    "score": task.get("score"),
                })
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(rows, key=lambda t: (t["created"], t["id"]), reverse=True)


def resolve_report_task(root, *, date: str, run_name: str) -> str | None:
    """Resolve a console task ID for a console-served daily report (/daily-reports/<date>/<run_name>/...)."""
    if not date or not run_name:
        return None
    rel_suffix = f"{date}/{run_name}"
    suffix = f"/{rel_suffix}"
    candidates: list[tuple[str, str]] = []
    for path in root.glob("*/task.json"):
        if not tasks.ID.fullmatch(path.parent.name):
            continue
        try:
            task = tasks.read_json(path)
        except (OSError, ValueError):
            continue
        if (task.get("config") or {}).get("subject_id", "agent_memory") != "agent_memory":
            continue
        if task.get("status") == "draft":
            continue
        batch = str(task.get("daily_batch_id") or "")
        run_dir = str(task.get("daily_run_dir") or "").replace("\\", "/").rstrip("/")
        target_id = str(task.get("daily_target_id") or "")
        matched = False
        if run_dir == rel_suffix or run_dir.endswith(suffix):
            matched = True
        elif batch == date and (target_id == run_name or run_dir == run_name or run_dir.endswith("/" + run_name)):
            matched = True
        if matched:
            candidates.append((str(task.get("created") or ""), str(task["id"])))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][1]


def _build_dir(folder):
    return folder / "run/artifacts/canonical/history-builds"


_HEAD_HISTORY_RE = re.compile(r'"history_id"\s*:\s*("(?:\\.|[^"\\])*")')
_HEAD_SAMPLE_RE = re.compile(r'"sample_id"\s*:\s*(-?\d+)')
_HEAD_SOURCE_RE = re.compile(r'"source_id"\s*:\s*("(?:\\.|[^"\\])*")')
_THINKING_RE = re.compile(r"<mem_thinking>\s*([\s\S]*?)\s*</mem_thinking>", re.IGNORECASE)


def _preview_text(text: str, limit: int = 120) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def _split_model_thinking(raw: str) -> tuple[str, str]:
    text = str(raw or "")
    if not text or "<mem_thinking>" not in text.lower():
        return text, ""
    thoughts = [m.group(1).strip() for m in _THINKING_RE.finditer(text) if m.group(1).strip()]
    cleaned = _THINKING_RE.sub("", text).strip()
    if not cleaned:
        return text.strip(), ""
    return cleaned, "\n\n".join(thoughts)


def _fast_extract_store_metadata(path):
    """Extract (history_id, sample_id, allocation) from head/tail slices without parsing multi-MB persisted_units."""
    size = path.stat().st_size
    if size <= 65536:
        build = tasks.read_json(path)
        allocation = build.get("allocation")
        return build["history_id"], build["sample_id"], allocation_from_mapping(allocation) if allocation else None
    with path.open("rb") as handle:
        head = handle.read(4096).decode("utf-8", errors="ignore")
        tail_len = min(size, 65536)
        handle.seek(size - tail_len)
        tail = handle.read(tail_len).decode("utf-8", errors="ignore")
    hm = _HEAD_HISTORY_RE.search(head)
    sm = _HEAD_SAMPLE_RE.search(head)
    # Anchor to top-level key (both legacy indent=2 and PR #40 compact indent=None formats)
    # so `"allocation"` inside unit content text cannot shadow it.
    if hm and sm:
        for marker in ('\n  "allocation":', ',"allocation":'):
            alloc_idx = tail.rfind(marker)
            if alloc_idx == -1:
                continue
            val_start = alloc_idx + len(marker)
            rest = tail[val_start:].lstrip()
            if rest.startswith("null"):
                return json.loads(hm.group(1)), int(sm.group(1)), None
            if rest.startswith("{"):
                brace_idx = tail.find("{", val_start)
                try:
                    allocation, _ = json.JSONDecoder().raw_decode(tail, brace_idx)
                    if isinstance(allocation, dict):
                        return json.loads(hm.group(1)), int(sm.group(1)), allocation_from_mapping(allocation)
                except (ValueError, KeyError, TypeError):
                    pass
    build = tasks.read_json(path)
    allocation = build.get("allocation")
    return build["history_id"], build["sample_id"], allocation_from_mapping(allocation) if allocation else None


@lru_cache(maxsize=2048)
def _store_metadata(path, mtime_ns, size):
    del mtime_ns, size
    # Keep only the locator and menu fields, never a full conversation in this cache.
    return _fast_extract_store_metadata(path)


def _tcp_listening(uri: str) -> bool:
    if not uri:
        return False
    parsed = urlsplit(uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port
    if not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=0.08):
            return True
    except OSError:
        return False


def _metadata(path):
    stat = path.stat()
    return _store_metadata(path, stat.st_mtime_ns, stat.st_size)


def _count_bytes_in_mmap(
    mm: mmap.mmap, needle: bytes, start: int, end: int, chunk_size: int = 1024 * 1024
) -> int:
    total = 0
    overlap = len(needle) - 1
    pos = start
    while pos < end:
        stop = min(end, pos + chunk_size)
        view_end = min(end, stop + overlap)
        total += mm[pos:view_end].count(needle)
        pos = stop
    return total


@lru_cache(maxsize=1024)
def _cached_store_unit_stats(path_str: str, mtime_ns: int, size: int) -> tuple[str, int]:
    """Return (source_id, persisted_unit_count) via streaming mmap scan without full JSON parsing."""
    del mtime_ns
    path = Path(path_str)
    if size <= 65536:
        doc = tasks.read_json(path)
        raw = doc.get("persisted_units")
        unit_count = len(raw) if isinstance(raw, list) else 0
        return str(doc.get("source_id") or ""), unit_count
    with path.open("rb") as handle:
        head = handle.read(4096).decode("utf-8", errors="ignore")
        sm = _HEAD_SOURCE_RE.search(head)
        source_id = json.loads(sm.group(1)) if sm else ""
        # Fast path for PR #40 compact history-builds: count units from the ~10x smaller sibling query index.
        query_index = path.parent.parent / "history-query-indexes" / path.name
        try:
            if query_index.is_file() and query_index.stat().st_size > 0:
                with query_index.open("rb") as idx_handle:
                    with mmap.mmap(idx_handle.fileno(), 0, access=mmap.ACCESS_READ) as imm:
                        if imm.find(b'"units_by_id":{}') != -1:
                            return str(source_id or ""), 0
                        u_idx = imm.find(b'"units_by_id":{')
                        if u_idx != -1:
                            return str(source_id or ""), _count_bytes_in_mmap(imm, b'{"unit_id":"', u_idx, len(imm))
        except OSError:
            pass
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            if mm.find(b'\n  "persisted_units": []') != -1 or mm.find(b',"persisted_units":[]') != -1:
                return str(source_id or ""), 0
            s_idx = mm.find(b'\n  "persisted_units": [')
            if s_idx != -1:
                e_idx = mm.find(b"\n  ],", s_idx)
                if e_idx == -1:
                    e_idx = mm.find(b"\n  ]\n", s_idx)
                if e_idx != -1:
                    # In valid indent=2 JSON, raw newlines cannot appear inside string literals,
                    # so "\n    {" inside persisted_units matches top-level unit objects 1:1.
                    return str(source_id or ""), _count_bytes_in_mmap(mm, b"\n    {", s_idx, e_idx)
    doc = tasks.read_json(path)
    raw = doc.get("persisted_units")
    unit_count = len(raw) if isinstance(raw, list) else 0
    return str(doc.get("source_id") or ""), unit_count


def _store_unit_stats(path: Path) -> tuple[str, int]:
    stat = path.stat()
    return _cached_store_unit_stats(str(path), stat.st_mtime_ns, stat.st_size)


def _is_question_failed(row: dict) -> bool:
    diag = row.get("diagnosis") if isinstance(row.get("diagnosis"), dict) else {}
    code = str(diag.get("code") or "")
    if code:
        return code != "passed"
    if row.get("status") not in (None, "succeeded", "ok", "passed"):
        return True
    if row.get("passed") is False:
        return True
    score = row.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool) and score < 1.0:
        return True
    return False


def _format_index_range(indices: list[int]) -> str:
    """Format sorted 1-based report indices concisely (e.g. '#1–#28', '#151', '#12–#14, #45')."""
    if not indices:
        return ""
    uniq = sorted({int(i) for i in indices if isinstance(i, int) and i > 0})
    if not uniq:
        return ""
    runs: list[tuple[int, int]] = []
    start = prev = uniq[0]
    for cur in uniq[1:]:
        if cur == prev + 1:
            prev = cur
        else:
            runs.append((start, prev))
            start = prev = cur
    runs.append((start, prev))
    if len(runs) > 4:
        # Handle constant-stride multi-cutoff indices (e.g., #2, #4, #6, #8, #10) cleanly
        if len(uniq) >= 3:
            steps = {b - a for a, b in zip(uniq, uniq[1:])}
            if len(steps) == 1:
                return f"#{uniq[0]}–#{uniq[-1]}（共 {len(uniq)} 题）"
        return f"#{uniq[0]}–#{uniq[-1]}（共 {len(uniq)} 题）"
    return ", ".join(f"#{a}" if a == b else f"#{a}–#{b}" for a, b in runs)


@lru_cache(maxsize=64)
def _cached_report_questions_by_history(
    report_path_str: str, mtime_ns: int, size: int
) -> tuple[tuple[dict, ...], dict[str, tuple[dict, ...]]]:
    del mtime_ns, size
    doc = tasks.read_json(Path(report_path_str))
    sec3 = doc.get("3_question_results_and_accuracy")
    if not isinstance(sec3, dict):
        return (), {}
    raw_questions = sec3.get("questions")
    if not isinstance(raw_questions, list):
        return (), {}
    has_primary_flag = any(
        isinstance(q, dict) and q.get("is_primary_cutoff") is True
        for q in raw_questions
    )
    all_primary: list[dict] = []
    grouped: dict[str, list[dict]] = {}
    pos = 0
    for q in raw_questions:
        if not isinstance(q, dict):
            continue
        if has_primary_flag and not q.get("is_primary_cutoff"):
            continue
        pos += 1
        raw_idx = q.get("index")
        q_idx = int(raw_idx) if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and raw_idx > 0 else pos
        enriched = dict(q)
        enriched["_report_index"] = q_idx
        all_primary.append(enriched)
        hid = str(q.get("history_id") or "")
        if hid:
            grouped.setdefault(hid, []).append(enriched)
    all_primary.sort(key=lambda item: (item["_report_index"], str(item.get("query_id") or "")))
    return tuple(all_primary), {
        hid: tuple(sorted(items, key=lambda item: (item["_report_index"], str(item.get("query_id") or ""))))
        for hid, items in grouped.items()
    }


def _report_questions_data(folder: Path) -> tuple[tuple[dict, ...], dict[str, tuple[dict, ...]]]:
    report_path = folder / "run/daily_eval_report.json"
    if not report_path.is_file():
        return (), {}
    try:
        stat = report_path.stat()
        return _cached_report_questions_by_history(
            str(report_path), stat.st_mtime_ns, stat.st_size
        )
    except (OSError, ValueError, TypeError):
        return (), {}


def _report_questions_index(folder: Path) -> dict[str, tuple[dict, ...]]:
    return _report_questions_data(folder)[1]


@lru_cache(maxsize=128)
def _store_catalog_cached(
    folder_str: str,
    build_dir_mtime_ns: int,
    build_file_count: int,
    report_sig: tuple[int, int],
    history: str | None,
) -> tuple[dict, ...]:
    del build_dir_mtime_ns, build_file_count, report_sig
    folder = Path(folder_str)
    q_index = _report_questions_index(folder)
    build_dir = _build_dir(folder)
    if not build_dir.is_dir():
        return ()
    by_hist: dict[str, tuple[tuple[int, str], dict]] = {}
    for path in sorted(build_dir.glob("*.json")):
        if HASH.fullmatch(path.stem):
            try:
                stat = path.stat()
                hist_id, sample, allocation = _metadata(path)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if not allocation:
                continue
            if history is not None and hist_id != history:
                continue
            try:
                source_id, unit_count = _store_unit_stats(path)
            except (OSError, ValueError, TypeError):
                source_id, unit_count = "", 0
            q_rows = q_index.get(hist_id, ())
            dataset = source_id or (str(q_rows[0].get("source_id") or "") if q_rows else "")
            dataset_label = (
                (str(q_rows[0].get("dataset_name") or "") if q_rows else "")
                or _DATASET_LABELS.get(dataset, dataset)
            )
            q_count = len(q_rows)
            f_count = sum(1 for q in q_rows if _is_question_failed(q))
            rep_indices = [int(q["_report_index"]) for q in q_rows if q.get("_report_index")]
            failed_indices = [int(q["_report_index"]) for q in q_rows if q.get("_report_index") and _is_question_failed(q)]
            rep_q = next((q for q in q_rows if _is_question_failed(q)), q_rows[0] if q_rows else None)
            rep_diag = rep_q.get("diagnosis") if isinstance(rep_q, dict) and isinstance(rep_q.get("diagnosis"), dict) else {}
            entry = {
                "id": path.stem,
                "name": hist_id,
                "sample": sample,
                "dataset": dataset,
                "dataset_label": dataset_label,
                "unit_count": unit_count,
                "question_count": q_count,
                "passed_count": q_count - f_count,
                "failed_count": f_count,
                "report_indices": rep_indices,
                "report_index_range": _format_index_range(rep_indices),
                "failed_indices": failed_indices,
                "sample_question": _preview_text(rep_q.get("question") or "", 140) if rep_q else "",
                "sample_query_id": str(rep_q.get("query_id") or "") if rep_q else "",
                "sample_diagnosis": str(rep_diag.get("label") or "") if (rep_q and _is_question_failed(rep_q)) else "",
            }
            rank_key = (stat.st_mtime_ns, path.name)
            prev = by_hist.get(hist_id)
            if prev is None or rank_key > prev[0]:
                by_hist[hist_id] = (rank_key, entry)
    stores = [item for _, item in by_hist.values()]
    return tuple(sorted(stores, key=lambda s: (s["sample"], s["name"])))


def store_catalog(folder, *, history: str | None = None):
    folder = Path(folder)
    build_dir = _build_dir(folder)
    try:
        bd_mtime_ns = build_dir.stat().st_mtime_ns
        bd_count = len(os.listdir(build_dir))
    except OSError:
        return []
    report_path = folder / "run/daily_eval_report.json"
    try:
        rst = report_path.stat()
        report_sig = (rst.st_mtime_ns, rst.st_size)
    except OSError:
        report_sig = (0, 0)
    return [dict(item) for item in _store_catalog_cached(str(folder), bd_mtime_ns, bd_count, report_sig, history)]


def task_questions_catalog(folder: Path) -> dict:
    """Return task-wide question index in exact report index order (#1..#N), joined with stores."""
    stores = store_catalog(folder)
    store_by_hist = {s["name"]: s for s in stores}
    all_primary, _ = _report_questions_data(folder)
    has_report = (folder / "run/daily_eval_report.json").is_file()
    has_report_html = (folder / "run/daily_eval_report.html").is_file()

    items: list[dict] = []
    ds_agg: dict[str, dict] = {}
    for s in stores:
        ds_key = s["dataset"] or "unknown"
        ds_label = s["dataset_label"] or ds_key
        entry = ds_agg.setdefault(ds_key, {
            "dataset": ds_key,
            "dataset_label": ds_label,
            "store_count": 0,
            "failed_store_count": 0,
            "question_count": 0,
            "failed_count": 0,
        })
        entry["store_count"] += 1
        if s["failed_count"] > 0:
            entry["failed_store_count"] += 1

    failed_total = 0
    for q in all_primary:
        hist_id = str(q.get("history_id") or "")
        st = store_by_hist.get(hist_id)
        failed = _is_question_failed(q)
        if failed:
            failed_total += 1
        diag = q.get("diagnosis") if isinstance(q.get("diagnosis"), dict) else {}
        ds_key = str(q.get("source_id") or (st["dataset"] if st else "") or "unknown")
        ds_label = str(
            q.get("dataset_name")
            or (st["dataset_label"] if st else "")
            or _DATASET_LABELS.get(ds_key, ds_key)
        )
        entry = ds_agg.setdefault(ds_key, {
            "dataset": ds_key,
            "dataset_label": ds_label,
            "store_count": 0,
            "failed_store_count": 0,
            "question_count": 0,
            "failed_count": 0,
        })
        entry["question_count"] += 1
        if failed:
            entry["failed_count"] += 1
        items.append({
            "index": int(q["_report_index"]),
            "query_id": str(q.get("query_id") or ""),
            "history_id": hist_id,
            "store_id": st["id"] if st else "",
            "has_snapshot": bool(st),
            "sample": st["sample"] if st else None,
            "dataset": ds_key,
            "dataset_label": ds_label,
            "question": _preview_text(q.get("question") or "", 200),
            "passed": not failed,
            "failed": failed,
            "score": q.get("score"),
            "diagnosis_code": str(diag.get("code") or ("passed" if not failed else "unknown")),
            "diagnosis_label": str(diag.get("label") or ("通过" if not failed else "未通过")),
            "diagnosis_reason": str(diag.get("reason") or ""),
            "unit_count": st["unit_count"] if st else 0,
            "report_index_range": st["report_index_range"] if st else f"#{int(q['_report_index'])}",
        })

    items.sort(key=lambda r: (r["index"], r["query_id"]))
    datasets = sorted(
        ds_agg.values(),
        key=lambda d: (-d["failed_count"], -d["question_count"], -d["store_count"], d["dataset_label"]),
    )
    return {
        "has_report": has_report,
        "has_report_html": has_report_html,
        "count": len(items),
        "failed_count": failed_total,
        "passed_count": len(items) - failed_total,
        "store_count": len(stores),
        "failed_store_count": sum(1 for s in stores if s["failed_count"] > 0),
        "datasets": datasets,
        "stores": stores,
        "items": items,
    }


@lru_cache(maxsize=16)
def _cached_persisted_units(path_str: str, mtime_ns: int, size: int) -> tuple[dict, ...]:
    del mtime_ns, size
    doc = tasks.read_json(Path(path_str))
    raw = doc.get("persisted_units")
    return tuple(raw) if isinstance(raw, list) else ()


@lru_cache(maxsize=256)
def _cached_query_index_unit_ids(path_str: str, mtime_ns: int, size: int) -> frozenset[str] | None:
    del mtime_ns, size
    doc = tasks.read_json(Path(path_str))
    raw = doc.get("units_by_id") if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        return None
    return frozenset(str(uid) for uid in raw if uid)


def _trim_incomplete_utf8_tail(data: bytes) -> bytes:
    """Drop an incomplete trailing UTF-8 multibyte sequence (at most 3 bytes)."""
    if not data:
        return data
    n = len(data)
    # Walk back up to 3 continuation bytes (0b10xxxxxx) to find a leading byte.
    i = n - 1
    while i >= max(0, n - 4) and (data[i] & 0xC0) == 0x80:
        i -= 1
    if i < 0:
        return data
    lead = data[i]
    if lead < 0x80:
        return data
    if (lead & 0xE0) == 0xC0:
        expected = 2
    elif (lead & 0xF0) == 0xE0:
        expected = 3
    elif (lead & 0xF8) == 0xF0:
        expected = 4
    else:
        return data
    if n - i < expected:
        return data[:i]
    return data


def _unit_search_blob(unit: dict) -> str:
    parts: list[str] = []
    for key in ("id", "tier", "lifecycle"):
        val = unit.get(key)
        if val:
            parts.append(str(val))
    layers = unit.get("layers")
    if isinstance(layers, dict):
        for lk in ("l0", "l1", "l2"):
            lv = layers.get(lk)
            if lv:
                parts.append(str(lv))
    segments = unit.get("segments")
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, dict) and seg.get("content"):
                parts.append(str(seg["content"]))
    for key in ("tags", "temporal", "provenance", "source_ref", "user_metadata", "system_metadata"):
        val = unit.get(key)
        if val:
            try:
                parts.append(json.dumps(val, ensure_ascii=False))
            except (TypeError, ValueError):
                parts.append(str(val))
    return "\n".join(parts).lower()


def _record_list(units, payload):
    offset, limit = payload.get("offset", 0), payload.get("limit", 20)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("分页参数无效")
    total_count = len(units)
    raw_query = payload.get("query")
    if raw_query is not None:
        if not isinstance(raw_query, str):
            raise ValueError("搜索关键词必须为字符串")
        q_norm = raw_query.strip().lower()
        if len(q_norm) > 500:
            raise ValueError("搜索关键词过长")
        if q_norm:
            tokens = [tok for tok in q_norm.split() if tok]
            matched = []
            for unit in units:
                blob = _unit_search_blob(unit)
                if all(tok in blob for tok in tokens):
                    matched.append(unit)
            units = matched
    tier_counts: dict[str, int] = {"": len(units)}
    for unit in units:
        tier = str(unit.get("tier") or "")
        if tier:
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
    rule = payload.get("filters")
    if rule is not None:
        if not isinstance(rule, dict) or rule.get("field") != "tier" or rule.get("op") != "eq":
            raise ValueError("仅支持按记忆层级过滤")
        units = [u for u in units if u.get("tier") == rule.get("value")]
    return {
        "count": len(units),
        "total_count": total_count,
        "tier_counts": tier_counts,
        "items": units[offset:offset + limit],
    }


def _questions_response(
    folder: Path,
    history_id: str,
    unit_ids: set[str] | frozenset[str],
    snapshot_unit_count: int,
) -> dict:
    report_path = folder / "run/daily_eval_report.json"
    has_report = report_path.is_file()
    q_rows = _report_questions_index(folder).get(history_id, ())
    items = []
    failed_count = 0
    for q in q_rows:
        failed = _is_question_failed(q)
        if failed:
            failed_count += 1
        diag = q.get("diagnosis") if isinstance(q.get("diagnosis"), dict) else {}
        ev = q.get("evidence_check") if isinstance(q.get("evidence_check"), dict) else {}
        raw_ctxs = q.get("retrieved_contexts") if isinstance(q.get("retrieved_contexts"), list) else []
        ctxs = []
        for ctx in raw_ctxs:
            if not isinstance(ctx, dict):
                continue
            uid = str(ctx.get("unit_id") or "")
            ctxs.append({
                "rank": ctx.get("rank"),
                "unit_id": uid,
                "score": ctx.get("score"),
                "timestamp": ctx.get("timestamp") or "",
                "speaker": ctx.get("speaker") or "",
                "content": ctx.get("content") or "",
                "is_gold": bool(ctx.get("is_gold")),
                "exists_in_snapshot": bool(uid and uid in unit_ids),
            })
        gold_items = []
        for gi in ev.get("gold_items") or ():
            if not isinstance(gi, dict):
                continue
            gold_items.append({
                "kind": gi.get("kind") or "",
                "event_id": gi.get("event_id") or "",
                "session_id": gi.get("session_id") or "",
                "timestamp": gi.get("timestamp") or "",
                "speaker": gi.get("speaker") or "",
                "text": gi.get("text") or "",
                "persisted_in_store": gi.get("persisted_in_store"),
                "retrieved_in_top_k": gi.get("retrieved_in_top_k"),
                "retrieved_rank": gi.get("retrieved_rank"),
            })
        clean_answer, thinking = _split_model_thinking(q.get("model_answer") or "")
        items.append({
            "index": int(q.get("_report_index") or 0),
            "query_id": str(q.get("query_id") or ""),
            "source_id": str(q.get("source_id") or ""),
            "dataset_name": str(q.get("dataset_name") or ""),
            "canonical_family": str(q.get("canonical_family") or q.get("raw_family") or ""),
            "top_k": q.get("top_k"),
            "status": str(q.get("status") or ""),
            "score": q.get("score"),
            "passed": not failed,
            "failed": failed,
            "result_label": str(q.get("result_label") or ""),
            "question": str(q.get("question") or ""),
            "question_time": str(q.get("question_time") or ""),
            "reference_answers": list(q.get("reference_answers") or ()),
            "model_answer": clean_answer,
            "model_thinking": thinking,
            "judge_rationale": str(q.get("judge_rationale") or ""),
            "error": str(q.get("error") or ""),
            "diagnosis": {
                "code": str(diag.get("code") or ("passed" if not failed else "unknown")),
                "label": str(diag.get("label") or ("通过" if not failed else "未通过")),
                "reason": str(diag.get("reason") or ""),
            },
            "evidence_check": {
                "gold_total": ev.get("gold_total", 0),
                "persisted_hits": ev.get("persisted_hits"),
                "retrieved_hits": ev.get("retrieved_hits"),
                "first_gold_rank": ev.get("first_gold_rank"),
                "gold_items": gold_items,
            },
            "retrieved_contexts": ctxs,
        })
    dataset = items[0]["source_id"] if items else ""
    dataset_label = items[0]["dataset_name"] if items else _DATASET_LABELS.get(dataset, dataset)
    return {
        "history_id": history_id,
        "dataset": dataset,
        "dataset_label": dataset_label,
        "has_report": has_report,
        "snapshot_unit_count": snapshot_unit_count,
        "count": len(items),
        "failed_count": failed_count,
        "passed_count": len(items) - failed_count,
        "items": items,
    }


def task_read(folder, store, operation, payload):
    if operation not in READS or not HASH.fullmatch(store):
        raise FileNotFoundError("未找到存储视图")
    path = _build_dir(folder) / (store + ".json")
    history_id, _, allocation = _metadata(path)
    if allocation is None:
        raise FileNotFoundError("此历史尚无存储分配")
    if allocation.run_id != tasks.read_json(folder / "run/mini8-run.json")["run_id"]:
        raise ValueError("存储分配与所选任务不一致")
    fields = dict(payload)
    layer = fields.pop("layer", 2) if operation in {"elasticsearch", "milvus"} else 2
    backend = BackendViews(allocation, layer)
    scope = asdict(allocation.scope)
    if operation == "backends":
        info = backend.describe()
        is_ephemeral = False
        backend_mode = "external"
        try:
            t_doc = tasks.read_json(folder / "task.json")
            backend_mode = str((t_doc.get("config") or {}).get("backend_mode") or "external")
            is_ephemeral = (
                bool(t_doc.get("ephemeral_backend_destroyed"))
                or backend_mode == "ephemeral-docker"
            )
        except (OSError, ValueError):
            is_ephemeral = False
        redis_uri = getattr(getattr(allocation, "redis", None), "url_identity", "")
        es_uri = getattr(getattr(allocation, "elasticsearch", None), "endpoint_identity", "")
        milvus_uri = getattr(getattr(allocation, "milvus", None), "uri_identity", "")
        offline = []
        if info.get("redis") and redis_uri and not _tcp_listening(redis_uri):
            info["redis"] = False
            offline.append("redis")
        if info.get("elasticsearch") and es_uri and not _tcp_listening(es_uri):
            info["elasticsearch"] = False
            offline.append("elasticsearch")
        if info.get("milvus") and milvus_uri and not _tcp_listening(milvus_uri):
            info["milvus"] = False
            offline.append("milvus")
        if offline:
            info["backends_offline"] = offline
            if is_ephemeral:
                info["ephemeral_recycled"] = True
        info["backend_mode"] = backend_mode
        info["mode"] = (
            "live"
            if (info.get("redis") or info.get("elasticsearch") or info.get("milvus"))
            else "snapshot"
        )
        return info
    if operation in {"redis", "elasticsearch", "milvus"}:
        if fields.pop("scope", None) not in (None, scope["org"] + "/" + scope["user"]):
            raise ValueError("所选范围与任务存储不一致")
        return getattr(backend, operation)(fields)
    if operation == "search":
        ctx = fields.get("context", {})
        if not isinstance(ctx, dict) or ctx.get("scope") != scope or ctx.get("extensions"):
            raise ValueError("请选择任务的全文检索范围")
        query, top_k = fields.get("query"), fields.get("top_k", 5)
        if not isinstance(query, str) or not query.strip() or type(top_k) is not int or not 1 <= top_k <= 50:
            raise ValueError("请输入查询并选择 1 至 50 个结果")
        started = perf_counter()
        found = backend.elasticsearch({"query": query}, search_limit=top_k)
        return {"items": found["items"], "trajectory": [{
            "stage": "全文召回", "channel": "Elasticsearch", "candidate_count": found["count"],
            "cost_ms": (perf_counter() - started) * 1000, "detail": {"index": backend.es_index, "scope": scope},
        }]}
    if fields.pop("scope", None) != scope:
        raise ValueError("所选范围与任务快照不一致")
    if operation == "questions":
        query_index = path.parent.parent / "history-query-indexes" / path.name
        unit_ids: frozenset[str] | None = None
        if query_index.is_file():
            try:
                q_stat = query_index.stat()
                unit_ids = _cached_query_index_unit_ids(str(query_index), q_stat.st_mtime_ns, q_stat.st_size)
            except (OSError, ValueError, TypeError):
                unit_ids = None
        if unit_ids is not None:
            return _questions_response(folder, history_id, unit_ids, len(unit_ids))
        p_stat = path.stat()
        all_units = _cached_persisted_units(str(path), p_stat.st_mtime_ns, p_stat.st_size)
        units = [u for u in all_units if u.get("scope") == scope]
        return _questions_response(
            folder,
            history_id,
            {str(u.get("id") or "") for u in units if u.get("id")},
            len(units),
        )
    p_stat = path.stat()
    all_units = _cached_persisted_units(str(path), p_stat.st_mtime_ns, p_stat.st_size)
    units = [u for u in all_units if u.get("scope") == scope]
    if operation == "list":
        return _record_list(units, fields)
    for unit in units:
        if unit.get("id") == fields.get("unit_id"):
            return unit
    raise FileNotFoundError("未找到记忆记录")


def log_page(folder, params):
    if set(params) - {"before", "after", "file"} or ("before" in params and "after" in params):
        raise ValueError("日志游标无效")
    before, after = (int(params[k]) if k in params else None for k in ("before", "after"))
    if any(v is not None and v < 0 for v in (before, after)):
        raise ValueError("日志游标超出范围")
    task_active = True
    try:
        t_doc = tasks.read_json(folder / "task.json")
        task_active = t_doc.get("status") in {"running", "queued"}
    except (OSError, ValueError):
        task_active = False
    with (folder / "execution.log").open("rb") as stream:
        stat = os.fstat(stream.fileno())
        size, file_id = stat.st_size, f"{stat.st_dev}:{stat.st_ino}"
        if params.get("file") != file_id:
            before = after = None
        if after is not None and after <= size:
            start, end = after, min(after + LOG_BYTES, size)
        else:
            end = min(size, before) if before is not None else size
            start = max(0, end - LOG_BYTES)
        def boundary(offset):
            if offset < size:
                for _ in range(3):
                    stream.seek(offset)
                    byte = stream.read(1)
                    if not offset or not byte or byte[0] & 0xC0 != 0x80:
                        break
                    offset -= 1
            return offset
        start, end = boundary(start), boundary(end)
        stream.seek(start)
        data = stream.read(end - start)
        if end == size and task_active:
            data = _trim_incomplete_utf8_tail(data)
    return {"start": start, "end": start + len(data), "text": data.decode("utf8", errors="replace"),
            "size": size, "file_id": file_id, "task_active": task_active}


def mcp_read(base, operation, body, params, authorization):
    if not base or operation not in MCP_READS | {"logs"}:
        raise FileNotFoundError("未配置本机 MCP Explorer")
    headers = {"Authorization": authorization} if authorization else {}
    try:
        with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
            url = f"{base}/explorer/api/{operation}"
            response = (client.get(url, params=params, headers=headers) if operation == "logs"
                        else client.post(url, json=body, headers=headers))
            if 300 <= response.status_code < 400:
                raise BackendError("MCP Explorer 返回重定向，请检查已配置的服务地址")
            return response.status_code, response.json()
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        raise BackendError("无法读取本机 MCP Explorer") from exc
