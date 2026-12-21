"""Live question index for running tasks, read from canonical query-result artifacts.

Before a task writes ``daily_eval_report.json`` the Inspector still needs answered
questions. Each ``query-results/<stem>.json`` shares its hashed stem with
``queries/<stem>.json`` (both keyed by ``query_id``), so one answered question is two
small file reads, cached per file stat so polling only parses newly written results.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval_workbench.server.services.explorer_builds import resolve_run_dir

_CONTEXT_CONTENT_CHARS = 600


def canonical_dir(folder: Path, name: str) -> Path:
    """Return ``<run_dir>/artifacts/canonical/<name>``."""
    return resolve_run_dir(folder) / "artifacts" / "canonical" / name


def dir_signature(path: Path) -> tuple[int, int] | None:
    """Return ``(mtime_ns, entry_count)`` for a directory, or ``None`` when absent."""
    try:
        st = path.stat()
        return st.st_mtime_ns, len(os.listdir(path))
    except OSError:
        return None


@lru_cache(maxsize=16)
def _query_order(queries_dir: str, mtime_ns: int, count: int) -> dict[str, int]:
    del mtime_ns, count
    stems = sorted(name[:-5] for name in os.listdir(queries_dir) if name.endswith(".json"))
    return {stem: idx for idx, stem in enumerate(stems, start=1)}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _primary_row(cutoffs: dict[str, Any], primary: int | None) -> tuple[int, dict[str, Any]] | None:
    rows = {int(k): v for k, v in cutoffs.items() if str(k).isdigit() and isinstance(v, dict)}
    if not rows:
        return None
    top_k = primary if primary in rows else max(rows)
    return top_k, rows[top_k]


def _compact_contexts(raw: Any, top_k: int) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for ctx in raw[:top_k]:
        if not isinstance(ctx, dict):
            continue
        out.append(
            {
                "rank": ctx.get("rank"),
                "unit_id": str(ctx.get("unit_id") or ""),
                "score": ctx.get("score"),
                "timestamp": str(ctx.get("timestamp") or ""),
                "speaker": str(ctx.get("speaker") or ""),
                "content": str(ctx.get("content") or "")[:_CONTEXT_CONTENT_CHARS],
            }
        )
    return out


@lru_cache(maxsize=8192)
def _live_row(
    result_str: str, mtime_ns: int, size: int, primary: int | None
) -> dict[str, Any] | None:
    del mtime_ns, size
    result_path = Path(result_str)
    payload = _read_json(result_path)
    if payload is None or not isinstance(payload.get("cutoffs"), dict):
        return None
    picked = _primary_row(payload["cutoffs"], primary)
    if picked is None:
        return None
    top_k, row = picked
    query_doc = _read_json(result_path.parent.parent / "queries" / result_path.name) or {}
    query = query_doc["query"] if isinstance(query_doc.get("query"), dict) else {}
    q_eval = query["evaluation"] if isinstance(query.get("evaluation"), dict) else {}
    evaluation = row["evaluation"] if isinstance(row.get("evaluation"), dict) else {}
    judge = row["judge"] if isinstance(row.get("judge"), dict) else {}
    answer = row["answer"] if isinstance(row.get("answer"), dict) else {}
    raw_score = evaluation.get("primary_metric_value", judge.get("primary_metric_value"))
    passed = judge.get("passed") if "passed" in judge else evaluation.get("judge_passed")
    status = str(evaluation.get("status") or "unknown")
    source_id = str(evaluation.get("source_id") or query_doc.get("source_id") or "")
    return {
        "query_id": str(payload.get("query_id") or evaluation.get("query_id") or ""),
        "history_id": str(payload.get("history_id") or evaluation.get("history_id") or ""),
        "source_id": source_id,
        "dataset_name": source_id,
        "top_k": top_k,
        "status": status,
        "score": float(raw_score) if isinstance(raw_score, (int, float)) else None,
        "passed": passed if isinstance(passed, bool) else None,
        "result_label": "",
        "question": str(query.get("question") or ""),
        "reference_answers": [str(a) for a in q_eval.get("reference_answers") or []],
        "model_answer": str(answer.get("answer") or ""),
        "judge_rationale": str(judge.get("rationale") or ""),
        "error": str(row["error"]) if row.get("error") else None,
        "retrieved_contexts": _compact_contexts(payload.get("retrieved_contexts"), top_k),
        "live": True,
    }


def live_question_rows(
    folder: Path, primary_cutoff: int | None = None
) -> tuple[tuple[dict[str, Any], ...], dict[str, tuple[dict[str, Any], ...]]]:
    """Return answered-question rows and a ``history_id`` index for a task without a report."""
    results_dir = canonical_dir(folder, "query-results")
    queries_dir = canonical_dir(folder, "queries")
    q_sig = dir_signature(queries_dir)
    order = _query_order(str(queries_dir), *q_sig) if q_sig else {}
    rows: list[dict[str, Any]] = []
    try:
        entries = list(os.scandir(results_dir))
    except OSError:
        return (), {}
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        cached = _live_row(entry.path, st.st_mtime_ns, st.st_size, primary_cutoff)
        if cached is None:
            continue
        rows.append({**cached, "index": order.get(entry.name[:-5], 0)})
    rows.sort(key=lambda r: (r["index"] or 1 << 30, r["query_id"]))
    by_history: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_history.setdefault(row["history_id"], []).append(row)
    return tuple(rows), {k: tuple(v) for k, v in by_history.items()}


def task_primary_cutoff(folder: Path) -> int | None:
    """Read the task's configured primary cutoff from ``task.json`` or ``mini8-run.json``."""
    doc = _read_json(Path(folder) / "task.json") or {}
    cfg = doc["config"] if isinstance(doc.get("config"), dict) else {}
    raw = cfg.get("cutoff")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    run_meta = _read_json(resolve_run_dir(folder) / "mini8-run.json") or {}
    for key in ("primary_cutoff", "cutoff"):
        val = run_meta.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


__all__ = ["canonical_dir", "dir_signature", "live_question_rows", "task_primary_cutoff"]
