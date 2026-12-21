"""Streaming single-file JSON export for Memory Explorer samples and tasks."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.server.services import explorer_builds as eb
from mem_eval_workbench.server.services import explorer_queries as eq
from mem_eval_workbench.server.services import explorer_writes as ew

_SAFE_FILE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_OMIT_UNIT_KEYS = frozenset({"scope", "system_metadata", "hierarchy"})
_COMPACT_SEPS = (",", ":")


@dataclass(frozen=True)
class _SampleExportCtx:
    run_root: Path
    store_id: str
    sample_unit_count: int
    unit_ids: set[str]
    units_by_id: Mapping[str, Mapping[str, Any]]
    events_by_id: Mapping[str, Mapping[str, Any]]
    events_by_session: Mapping[str, list[Mapping[str, Any]]]
    session_event_ids: Mapping[str, list[str]]
    key2ids: Mapping[str, Any]
    failed_by_eid: Mapping[str, Any]


def _safe_slug(raw: str, fallback: str = "sample") -> str:
    cleaned = _SAFE_FILE_RE.sub("_", str(raw or "").strip()).strip("._-")
    return cleaned[:48] if cleaned else fallback


def _sanitize_task_meta(task_id: str, meta: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "name": str(meta.get("name") or task_id),
        "status": str(meta.get("status") or ""),
        "created": str(meta.get("created") or ""),
        "daily_batch_id": str(meta.get("daily_batch_id") or ""),
        "cutoff": meta.get("cutoff"),
        "commit": str(meta.get("commit") or ""),
        "sut_ref": str(meta.get("sut_ref") or ""),
    }


def _read_expected_run_id(folder: Path) -> str:
    run_meta_path = eb.resolve_run_dir(folder) / "mini8-run.json"
    if not run_meta_path.is_file():
        return ""
    try:
        meta = json.loads(run_meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(meta.get("run_id") or "").strip() if isinstance(meta, Mapping) else ""


def _resolve_gold_eids_and_raw(
    gi: Mapping[str, Any], ctx: _SampleExportCtx
) -> tuple[list[str], str]:
    kind = str(gi.get("kind") or "event")
    eid = str(gi.get("event_id") or "")
    sid = str(gi.get("session_id") or "")
    if kind == "session" and sid:
        sess_events = ctx.events_by_session.get(sid, [])
        eids = [str(e.get("event_id") or "") for e in sess_events if e.get("event_id")]
        if not eids:
            eids = list(ctx.session_event_ids.get(sid, ()))
        raw_content = "\n".join(
            str(e.get("content") or "") for e in sess_events if e.get("content")
        ) or str(gi.get("text") or "")
        return eids, raw_content
    ev_row = ctx.events_by_id.get(eid) or {}
    return ([eid] if eid else []), str(ev_row.get("content") or gi.get("text") or "")


def _collect_gold_persisted(
    gi: Mapping[str, Any], eids: list[str], ctx: _SampleExportCtx
) -> tuple[list[dict[str, Any]], Any]:
    seen_uids: set[str] = set()
    persisted_list: list[dict[str, Any]] = []
    rejected: Any = None
    for cur_eid in eids:
        if rejected is None and cur_eid in ctx.failed_by_eid:
            rejected = ctx.failed_by_eid[cur_eid]
        raw_uids = ctx.key2ids.get(cur_eid)
        if not isinstance(raw_uids, list):
            continue
        for raw_uid in raw_uids:
            uid = str(raw_uid or "")
            if uid and uid not in seen_uids and uid in ctx.units_by_id:
                seen_uids.add(uid)
                persisted_list.append(ew.export_unit_summary(ctx.units_by_id[uid]))
    for snip in gi.get("persisted_snippets") or ():
        if not isinstance(snip, Mapping):
            continue
        uid = str(snip.get("unit_id") or "")
        if uid and uid not in seen_uids and uid in ctx.units_by_id:
            seen_uids.add(uid)
            persisted_list.append(ew.export_unit_summary(ctx.units_by_id[uid]))
    return persisted_list, rejected


def _build_evidence_writes(row: Mapping[str, Any], ctx: _SampleExportCtx) -> list[dict[str, Any]]:
    ev_check = row.get("evidence_check")
    if not isinstance(ev_check, Mapping):
        return []
    gold_items = ev_check.get("gold_items")
    if not isinstance(gold_items, list):
        return []
    out: list[dict[str, Any]] = []
    for gi in gold_items:
        if not isinstance(gi, Mapping):
            continue
        eids, raw_content = _resolve_gold_eids_and_raw(gi, ctx)
        persisted_list, rejected = _collect_gold_persisted(gi, eids, ctx)
        if persisted_list:
            persisted_flag: Any = True
        elif rejected is not None:
            persisted_flag = False
        elif isinstance(gi.get("persisted_in_store"), bool):
            persisted_flag = gi["persisted_in_store"]
        else:
            persisted_flag = False if eids else None
        out.append(
            {
                "kind": str(gi.get("kind") or "event"),
                "event_id": str(gi.get("event_id") or ""),
                "session_id": str(gi.get("session_id") or ""),
                "timestamp": str(gi.get("timestamp") or ""),
                "raw_content": raw_content,
                "persisted_in_store": persisted_flag,
                "rejected": rejected,
                "persisted_units": persisted_list,
            }
        )
    return out


def _build_export_query(
    row: Mapping[str, Any],
    ctx: _SampleExportCtx,
    evidence_writes: list[dict[str, Any]],
) -> dict[str, Any]:
    full_ctxs = eb.full_retrieved_contexts(ctx.run_root, row, max_content_chars=0)
    raw_ctxs = full_ctxs if full_ctxs is not None else (row.get("retrieved_contexts") or [])
    ctxs: list[dict[str, Any]] = []
    if isinstance(raw_ctxs, list):
        for item in raw_ctxs:
            if isinstance(item, Mapping):
                uid = str(item.get("unit_id") or "")
                ctxs.append({**item, "exists_in_snapshot": bool(uid and uid in ctx.unit_ids)})
    return {
        "index": row.get("index"),
        "query_id": str(row.get("query_id") or ""),
        "history_id": str(row.get("history_id") or ""),
        "store_id": ctx.store_id,
        "dataset": str(row.get("source_id") or row.get("dataset") or ""),
        "top_k": row.get("top_k"),
        "question": str(row.get("question") or ""),
        "question_time": str(row.get("question_time") or ""),
        "reference_answers": list(row.get("reference_answers") or ()),
        "model_answer": str(row.get("model_answer") or ""),
        "passed": _row_passed(row),
        "score": row.get("score"),
        "error": row.get("error"),
        "diagnosis": row.get("diagnosis"),
        "judge_rationale": str(row.get("judge_rationale") or ""),
        "evidence_check": row.get("evidence_check"),
        "evidence_writes": evidence_writes,
        "sample_persisted_unit_count": ctx.sample_unit_count,
        "retrieved_contexts": ctxs,
    }


def _index_session_event_ids(key_sessions: Mapping[str, Any]) -> dict[str, list[str]]:
    by_sid: dict[str, list[str]] = {}
    for raw_eid, raw_sids in key_sessions.items():
        eid = str(raw_eid or "").strip()
        if not eid:
            continue
        sids = raw_sids if isinstance(raw_sids, list) else ([raw_sids] if raw_sids else [])
        for raw_sid in sids:
            sid = str(raw_sid or "").strip()
            if sid:
                by_sid.setdefault(sid, []).append(eid)
    return by_sid


def _trim_exported_unit(unit: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in unit.items() if k not in _OMIT_UNIT_KEYS}


def _observer_summary(observer: Mapping[str, Any]) -> dict[str, Any]:
    if not observer:
        return {}
    out: dict[str, Any] = {}
    for key in ("schema_version", "extraction_count", "retrieval_count", "stage_count"):
        if key in observer:
            out[key] = observer[key]
    if "extraction_count" not in out and isinstance(observer.get("extractions"), list):
        out["extraction_count"] = len(observer["extractions"])
    if "stage_count" not in out and isinstance(observer.get("stages"), list):
        out["stage_count"] = len(observer["stages"])
    return out


def _build_sample_export(
    folder: Path,
    store_path: Path,
    qrows: tuple[dict[str, Any], ...],
    *,
    expected_run_id: str = "",
    include_observer: bool = False,
) -> dict[str, Any]:
    run_root = eb.resolve_run_dir(folder)
    store_id = store_path.stem
    history_id, build_doc, allocation = eb.read_build_metadata(store_path)
    if allocation is None:
        raise ValueError("此历史尚无存储分配")
    if expected_run_id and allocation.run_id != expected_run_id:
        raise ValueError("存储分配与所选任务不一致")
    scope = asdict(allocation.scope)
    key2ids = ew.as_mapping(build_doc.get("key2ids"))
    key_sessions = ew.as_mapping(build_doc.get("key_sessions"))
    failed_list, failed_by_eid = ew.extract_failed_adds(build_doc)
    has_raw, input_events = ew.read_raw_history_events(folder, store_id, history_id)

    raw_units = build_doc.get("persisted_units")
    units: list[dict[str, Any]] = []
    if isinstance(raw_units, list):
        for u in raw_units:
            if isinstance(u, dict) and u.get("scope") == scope:
                units.append(u)
    units_by_id = {str(u["id"]): u for u in units if u.get("id")}

    events_by_id = {ev["event_id"]: ev for ev in input_events if ev.get("event_id")}
    events_by_session: dict[str, list[Mapping[str, Any]]] = {}
    for ev in input_events:
        if ev.get("session_id"):
            events_by_session.setdefault(ev["session_id"], []).append(ev)

    ctx = _SampleExportCtx(
        run_root=run_root,
        store_id=store_id,
        sample_unit_count=len(units),
        unit_ids=set(units_by_id),
        units_by_id=units_by_id,
        events_by_id=events_by_id,
        events_by_session=events_by_session,
        session_event_ids=_index_session_event_ids(key_sessions),
        key2ids=key2ids,
        failed_by_eid=failed_by_eid,
    )
    queries = [_build_export_query(row, ctx, _build_evidence_writes(row, ctx)) for row in qrows]

    observer = ew.as_mapping(build_doc.get("observer"))
    raw_sample = build_doc.get("sample_id")
    sample_id = (
        int(raw_sample)
        if isinstance(raw_sample, int) and not isinstance(raw_sample, bool)
        else None
    )
    memory_writes: dict[str, Any] = {
        "has_raw_history": has_raw,
        "add_infer": build_doc.get("add_infer"),
        "seeded_event_count": build_doc.get("seeded_event_count", len(input_events)),
        "persisted_unit_count": len(units),
        "failed_add_count": len(failed_list),
        "failed_adds": failed_list,
        "input_events": input_events,
        "key2ids": dict(key2ids),
        "persisted_units": [_trim_exported_unit(u) for u in units],
        "observer_summary": _observer_summary(observer),
    }
    if include_observer:
        memory_writes["observer"] = dict(observer)
    return {
        "store_id": store_id,
        "history_id": history_id,
        "sample_id": sample_id,
        "dataset": str(build_doc.get("source_id") or ""),
        "scope": scope,
        "memory_writes": memory_writes,
        "queries": queries,
    }


def _collect_summary_and_targets(
    folder: Path, *, store_id: str | None
) -> tuple[
    list[tuple[Path, str]],
    dict[str, tuple[dict[str, Any], ...]],
    list[dict[str, Any]],
    dict[str, int],
]:
    all_rows, by_history = eq.task_question_rows(folder)
    bdir = eb.build_dir(folder)
    targets: list[tuple[Path, str]] = []
    persisted_total = 0
    matched_hids: set[str] = set()
    if store_id is not None:
        if not eb.HASH_RE.fullmatch(store_id):
            raise FileNotFoundError("未找到存储视图")
        path = bdir / f"{store_id}.json"
        if not path.is_file():
            raise FileNotFoundError("未找到历史构建快照")
        summary = eb.read_build_summary(path)
        if summary is None or not summary.get("has_allocation"):
            raise FileNotFoundError("历史构建快照已损坏或无存储分配")
        hid = str(summary["history_id"])
        targets.append((path, hid))
        matched_hids.add(hid)
        persisted_total = int(summary["unit_count"])
        scoped_rows = list(by_history.get(hid, ()))
        unmatched: list[dict[str, Any]] = []
    else:
        if bdir.is_dir():
            for path in sorted(bdir.glob("*.json")):
                if not eb.HASH_RE.fullmatch(path.stem):
                    continue
                summary = eb.read_build_summary(path)
                if summary is None or not summary.get("has_allocation"):
                    continue
                hid = str(summary["history_id"])
                targets.append((path, hid))
                matched_hids.add(hid)
                persisted_total += int(summary["unit_count"])
        scoped_rows = list(all_rows)
        unmatched = [
            dict(r) for r in all_rows if str(r.get("history_id") or "") not in matched_hids
        ]

    failed_cnt = sum(1 for r in scoped_rows if not _row_passed(r))
    stats = {
        "sample_count": len(targets),
        "persisted_unit_count": persisted_total,
        "question_count": len(scoped_rows),
        "failed_question_count": failed_cnt,
        "unmatched_question_count": len(unmatched),
    }
    return targets, by_history, unmatched, stats


def _row_passed(row: Mapping[str, Any]) -> bool:
    if isinstance(row.get("passed"), bool):
        return bool(row["passed"])
    score = row.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        return float(score) >= 0.5
    return False


def build_export_stream(
    folder: Path,
    task_id: str,
    task_meta: Mapping[str, Any],
    *,
    store_id: str | None = None,
    include_observer: bool = False,
) -> tuple[str, Iterator[bytes]]:
    """Validate targets upfront and return ``(filename, json_bytes_iterator)``."""
    targets, by_history, unmatched, stats = _collect_summary_and_targets(folder, store_id=store_id)
    expected_run_id = _read_expected_run_id(folder)
    preloaded_sample: dict[str, Any] | None = None
    if store_id is not None:
        path, hid = targets[0]
        try:
            preloaded_sample = _build_sample_export(
                folder,
                path,
                by_history.get(hid, ()),
                expected_run_id=expected_run_id,
                include_observer=include_observer,
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise FileNotFoundError("历史构建快照不可导出") from exc
        stats["persisted_unit_count"] = int(
            preloaded_sample["memory_writes"]["persisted_unit_count"]
        )

    suffix = "all" if store_id is None else _safe_slug(targets[0][1], store_id[:10])
    filename = f"mem-eval-{_safe_slug(task_id[:8], 'task')}-{suffix}.json"
    header = {
        "schema_version": 1,
        "exported_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "export_scope": "sample" if store_id is not None else "task",
        "include_observer": include_observer,
        "task": _sanitize_task_meta(task_id, task_meta),
        "summary": stats,
    }

    def _stream() -> Iterator[bytes]:
        head_json = json.dumps(header, ensure_ascii=False, separators=_COMPACT_SEPS)
        yield (head_json[:-1] + ',"samples":[').encode("utf-8")
        if preloaded_sample is not None:
            yield json.dumps(preloaded_sample, ensure_ascii=False, separators=_COMPACT_SEPS).encode(
                "utf-8"
            )
        else:
            emitted = 0
            for path, hid in targets:
                try:
                    sample_obj = _build_sample_export(
                        folder,
                        path,
                        by_history.get(hid, ()),
                        expected_run_id=expected_run_id,
                        include_observer=include_observer,
                    )
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if emitted > 0:
                    yield b","
                yield json.dumps(sample_obj, ensure_ascii=False, separators=_COMPACT_SEPS).encode(
                    "utf-8"
                )
                emitted += 1
        yield b'],"unmatched_queries":'
        yield json.dumps(unmatched, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
        yield b"}"

    return filename, _stream()


__all__ = ["build_export_stream"]
