"""Deterministic per-question evidence verification, root-cause diagnosis, and summary."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mem_eval.metrics.failure_diagnosis.taxonomy import (
    FAILURE_DISPLAY_ORDER,
    answer_contains_reference,
    as_str_list,
    failure_label,
    has_date_in_text,
    is_failed_or_imperfect,
    is_temporal_question,
    safe_rank,
    text_matches_gold,
)


@dataclass(frozen=True)
class DiagnosisInput:
    """Typed parameter bundle for ``diagnose_question``."""

    status: str
    passed: bool | None
    score: float | None
    error: str | None
    top_k: int
    canonical_family: str
    raw_family: str
    question: str
    reference_answers: Sequence[str]
    model_answer: str
    gold_events: Sequence[Mapping[str, Any]]
    retrieved_contexts: Sequence[Mapping[str, Any]]
    history_build_index: Mapping[str, Any] | None = None
    max_contexts_failed: int = 20
    max_contexts_passed: int = 5


def _check_persistence(
    gold: Mapping[str, Any],
    units_by_event: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[bool | None, list[dict[str, str]]]:
    kind = str(gold.get("kind") or "event")
    eid = str(gold.get("event_id") or "")
    snippets: list[dict[str, str]] = []
    if kind == "event" and eid:
        matched_units = list(units_by_event.get(eid) or ())
        for unit in matched_units[:3]:
            snippets.append(
                {
                    "unit_id": str(unit.get("unit_id") or ""),
                    "timestamp": str(unit.get("timestamp") or ""),
                    "content": str(unit.get("content") or ""),
                }
            )
        return len(matched_units) > 0, snippets
    if kind == "session":
        sess_eids = as_str_list(gold.get("session_event_ids"))
        matched_units = []
        seen_u: set[str] = set()
        for se in sess_eids:
            for unit in units_by_event.get(se) or ():
                uid_str = str(unit.get("unit_id") or "")
                if uid_str not in seen_u:
                    seen_u.add(uid_str)
                    matched_units.append(unit)
        for unit in matched_units[:2]:
            snippets.append(
                {
                    "unit_id": str(unit.get("unit_id") or ""),
                    "timestamp": str(unit.get("timestamp") or ""),
                    "content": str(unit.get("content") or ""),
                }
            )
        return (len(matched_units) > 0 if sess_eids else None), snippets
    return None, snippets


def _find_retrieval_hit(
    gold: Mapping[str, Any],
    contexts: Sequence[Mapping[str, Any]],
) -> tuple[int | None, int | None, str, str]:
    kind = str(gold.get("kind") or "event")
    eid = str(gold.get("event_id") or "")
    sid = str(gold.get("session_id") or "")
    g_text = str(gold.get("text") or "")

    for ctx_idx, ctx in enumerate(contexts):
        rank = int(ctx["rank"])
        c_content = str(ctx.get("_full_content") or ctx.get("content") or "")
        if kind == "event" and eid and eid in ctx["event_ids"]:
            return ctx_idx, rank, c_content, "provenance"
        sid_match = sid in ctx["session_ids"] or str(ctx.get("session_id") or "") == sid
        if kind == "session" and sid and sid_match:
            return ctx_idx, rank, c_content, "session_provenance"

    candidate_texts = (
        as_str_list(gold.get("session_turn_texts"))
        if kind == "session" and gold.get("session_turn_texts")
        else ([g_text] if g_text else [])
    )
    if candidate_texts:
        for ctx_idx, ctx in enumerate(contexts):
            rank = int(ctx["rank"])
            c_content = str(ctx.get("_full_content") or ctx.get("content") or "")
            if any(text_matches_gold(c_content, cand) for cand in candidate_texts):
                return ctx_idx, rank, c_content, "text_overlap"
    return None, None, "", ""


def _evaluate_gold_evidence(
    inp: DiagnosisInput,
    contexts: Sequence[Mapping[str, Any]],
    has_build: bool,
    units_by_event: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[dict[str, Any], set[int], int, int]:
    gold_hit_indices: set[int] = set()
    gold_hit_ranks: set[int] = set()
    gold_items_out: list[dict[str, Any]] = []
    persisted_hits = 0
    retrieved_hits = 0
    gold_with_ts_and_hit = 0
    gold_hit_has_date = 0

    for gold in inp.gold_events:
        if not isinstance(gold, Mapping):
            continue
        persisted_in_store: bool | None = None
        persisted_snippets: list[dict[str, str]] = []
        if has_build:
            persisted_in_store, persisted_snippets = _check_persistence(gold, units_by_event)
        if persisted_in_store is True:
            persisted_hits += 1

        hit_idx, hit_rank, hit_content, hit_mode = _find_retrieval_hit(gold, contexts)
        retrieved_in_top_k = hit_rank is not None
        g_ts = str(gold.get("timestamp") or "")
        if hit_rank is not None and hit_idx is not None:
            retrieved_hits += 1
            gold_hit_indices.add(hit_idx)
            gold_hit_ranks.add(hit_rank)
            if g_ts:
                gold_with_ts_and_hit += 1
                if has_date_in_text(hit_content):
                    gold_hit_has_date += 1

        gold_items_out.append(
            {
                "kind": str(gold.get("kind") or "event"),
                "event_id": str(gold.get("event_id") or ""),
                "session_id": str(gold.get("session_id") or ""),
                "timestamp": g_ts,
                "speaker": str(gold.get("speaker") or ""),
                "text": str(gold.get("text") or ""),
                "persisted_in_store": persisted_in_store,
                "persisted_snippets": persisted_snippets,
                "retrieved_in_top_k": retrieved_in_top_k,
                "retrieved_rank": hit_rank,
                "match_mode": hit_mode,
                "retrieved_content_has_date": (
                    has_date_in_text(hit_content) if retrieved_in_top_k else None
                ),
            }
        )

    gold_total = len(gold_items_out)
    evidence_check = {
        "gold_total": gold_total,
        "persisted_hits": persisted_hits if (has_build and gold_total > 0) else None,
        "retrieved_hits": retrieved_hits if gold_total > 0 else None,
        "evidence_recall_at_k": round(retrieved_hits / gold_total, 4) if gold_total > 0 else None,
        "first_gold_rank": min(gold_hit_ranks) if gold_hit_ranks else None,
        "gold_content_has_date": (gold_hit_has_date > 0 if gold_with_ts_and_hit > 0 else None),
        "gold_items": gold_items_out,
    }
    return evidence_check, gold_hit_indices, gold_with_ts_and_hit, gold_hit_has_date


def _make_diagnosis(code: str, reason: str) -> dict[str, str]:
    return {"code": code, "label": failure_label(code), "reason": reason}


def _classify_gold_failure(
    inp: DiagnosisInput,
    evidence_check: Mapping[str, Any],
    has_build: bool,
    gold_with_ts_and_hit: int,
    gold_hit_has_date: int,
) -> dict[str, str]:
    gold_items = evidence_check["gold_items"]
    gold_total = int(evidence_check["gold_total"])
    retrieved_hits = int(evidence_check["retrieved_hits"] or 0)
    persisted_hits = int(evidence_check["persisted_hits"] or 0)

    missing_persisted = [
        item["event_id"] or item["session_id"]
        for item in gold_items
        if item["persisted_in_store"] is False
    ]
    missing_retrieved = [
        item["event_id"] or item["session_id"]
        for item in gold_items
        if not item["retrieved_in_top_k"]
    ]
    hit_ids_str = "、".join(
        f"{item['event_id'] or item['session_id']}(#{item['retrieved_rank']})"
        for item in gold_items
        if item["retrieved_in_top_k"]
    )

    if retrieved_hits == 0:
        if has_build and missing_persisted and len(missing_persisted) == gold_total:
            return _make_diagnosis(
                "extraction_loss",
                f"标准证据（{'、'.join(missing_persisted)}）在记忆写入/抽取阶段未落库，导致检索阶段无法召回。",
            )
        store_note = f"已入库 {persisted_hits}/{gold_total} 条，" if has_build else ""
        return _make_diagnosis(
            "retrieval_miss",
            (
                f"{store_note}标准证据（{'、'.join(missing_retrieved)}）"
                f"均未进入 Top {inp.top_k} 召回结果。"
            ),
        )

    if retrieved_hits < gold_total:
        extra = (
            f"（其中 {'、'.join(missing_persisted)} 写入阶段未落库）"
            if has_build and missing_persisted
            else ""
        )
        return _make_diagnosis(
            "partial_retrieval",
            f"多证据题仅召回 {retrieved_hits}/{gold_total} 条：已命中 {hit_ids_str}，"
            f"缺失 {'、'.join(missing_retrieved)}{extra}。",
        )

    if (
        is_temporal_question(
            inp.canonical_family, inp.raw_family, inp.question, inp.reference_answers
        )
        and gold_with_ts_and_hit > 0
        and gold_hit_has_date == 0
    ):
        ts_samples = "、".join(
            sorted({item["timestamp"] for item in gold_items if item["timestamp"]})
        )
        return _make_diagnosis(
            "metadata_loss",
            f"标准证据已进入 Top {inp.top_k}（{hit_ids_str}，原始时间：{ts_samples}），"
            "但送入作答模型的文本中缺失日期/时间戳信息。",
        )

    if answer_contains_reference(inp.model_answer, inp.reference_answers):
        return _make_diagnosis(
            "judge_error_suspect",
            f"标准证据已全部召回（{hit_ids_str}）且作答中出现标准答案核心内容，但判分未通过，建议复核判分。",
        )

    return _make_diagnosis(
        "answer_reasoning_error",
        f"标准证据已全部进入 Top {inp.top_k}（{hit_ids_str}），但作答模型未能给出正确结论。",
    )


def diagnose_question(
    spec: DiagnosisInput | None = None,
    **kwargs: Any,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Compute ``(evidence_check, diagnosis, compact_retrieved_contexts)`` for one cutoff."""
    inp = spec if spec is not None else DiagnosisInput(**kwargs)
    has_build = bool(
        isinstance(inp.history_build_index, Mapping) and inp.history_build_index.get("has_build")
    )
    units_by_event: Mapping[str, Sequence[Mapping[str, Any]]] = (
        inp.history_build_index.get("units_by_event", {})
        if has_build and inp.history_build_index is not None
        else {}
    )

    contexts: list[dict[str, Any]] = []
    for idx, raw_ctx in enumerate(inp.retrieved_contexts[: inp.top_k], start=1):
        if not isinstance(raw_ctx, Mapping):
            continue
        ctx = dict(raw_ctx)
        ctx["rank"] = safe_rank(ctx.get("rank"), fallback=idx)
        ctx["event_ids"] = as_str_list(ctx.get("event_ids"))
        ctx["session_ids"] = as_str_list(ctx.get("session_ids"))
        contexts.append(ctx)

    evidence_check, gold_hit_indices, gold_with_ts_and_hit, gold_hit_has_date = (
        _evaluate_gold_evidence(inp, contexts, has_build, units_by_event)
    )
    for ctx_idx, ctx in enumerate(contexts):
        ctx.pop("_full_content", None)
        ctx["is_gold"] = ctx_idx in gold_hit_indices

    imperfect = is_failed_or_imperfect(status=inp.status, passed=inp.passed, score=inp.score)
    max_keep = inp.max_contexts_failed if imperfect else inp.max_contexts_passed
    compact_contexts = sorted(
        [ctx for idx, ctx in enumerate(contexts) if idx < max_keep or ctx.get("is_gold")],
        key=lambda c: int(c["rank"]),
    )

    gold_total = int(evidence_check["gold_total"])
    retrieved_hits = int(evidence_check["retrieved_hits"] or 0)
    first_gold_rank = evidence_check["first_gold_rank"]

    if not imperfect:
        reason = (
            f"通过；标准证据命中 {retrieved_hits}/{gold_total}（最高排第 {first_gold_rank} 位）"
            if gold_total > 0 and first_gold_rank is not None
            else "通过"
        )
        return evidence_check, _make_diagnosis("passed", reason), compact_contexts
    if inp.status != "succeeded" or inp.error:
        reason = f"执行状态为 {inp.status}" + (f"：{inp.error}" if inp.error else "")
        return evidence_check, _make_diagnosis("runtime_error", reason), compact_contexts
    if gold_total == 0:
        if answer_contains_reference(inp.model_answer, inp.reference_answers):
            diag = _make_diagnosis(
                "judge_error_suspect",
                "回答文本中已包含标准答案核心片段，但自动判分未通过，建议复核判分结果。",
            )
        else:
            diag = _make_diagnosis(
                "unattributed_error",
                "该题未标注金标证据 ID，请结合下方模型作答与 Top K 召回内容人工复核。",
            )
        return evidence_check, diag, compact_contexts

    diagnosis = _classify_gold_failure(
        inp, evidence_check, has_build, gold_with_ts_and_hit, gold_hit_has_date
    )
    return evidence_check, diagnosis, compact_contexts


def summarize_failure_diagnoses(
    question_rows: Sequence[Mapping[str, Any]],
    *,
    primary_cutoff: int,
) -> dict[str, Any]:
    """Aggregate root-cause failure counts and Evidence Recall@K at the primary cutoff."""
    primary_rows: list[Mapping[str, Any]] = []
    for row in question_rows:
        is_primary = row.get("is_primary_cutoff")
        if is_primary or (is_primary is None and row.get("top_k") == primary_cutoff):
            primary_rows.append(row)
    counts: Counter[str] = Counter()
    qids_by_code: dict[str, list[str]] = defaultdict(list)
    failed_count = 0
    gold_recalls: list[float] = []
    gold_hit_full = 0

    for row in primary_rows:
        raw_ev = row.get("evidence_check")
        ev: Mapping[str, Any] = raw_ev if isinstance(raw_ev, Mapping) else {}
        if ev.get("evidence_recall_at_k") is not None:
            recall = float(ev["evidence_recall_at_k"])
            gold_recalls.append(recall)
            if recall >= 1.0 - 1e-6:
                gold_hit_full += 1
        raw_diag = row.get("diagnosis")
        diag: Mapping[str, Any] = raw_diag if isinstance(raw_diag, Mapping) else {}
        code = str(diag.get("code") or "")
        if code and code != "passed":
            failed_count += 1
            counts[code] += 1
            qids_by_code[code].append(str(row.get("query_id") or ""))

    by_category: list[dict[str, Any]] = []
    seen: set[str] = set()
    for code in (*FAILURE_DISPLAY_ORDER, *sorted(counts)):
        if code in seen or counts[code] <= 0:
            continue
        seen.add(code)
        cnt = counts[code]
        by_category.append(
            {
                "code": code,
                "label": failure_label(code),
                "count": cnt,
                "share_percent": round(cnt * 100.0 / failed_count, 2) if failed_count > 0 else 0.0,
                "query_ids": qids_by_code[code],
            }
        )

    return {
        "primary_cutoff": primary_cutoff,
        "total_questions": len(primary_rows),
        "failed_or_imperfect_count": failed_count,
        "gold_annotated_count": len(gold_recalls),
        "gold_full_hit_count": gold_hit_full,
        "evidence_recall_at_k_percent": (
            round(sum(gold_recalls) * 100.0 / len(gold_recalls), 2) if gold_recalls else None
        ),
        "by_category": by_category,
    }


__all__ = [
    "DiagnosisInput",
    "diagnose_question",
    "summarize_failure_diagnoses",
]
