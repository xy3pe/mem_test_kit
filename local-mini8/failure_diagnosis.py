"""Deterministic per-question evidence matching and root-cause failure diagnosis.

Works identically on:
  - Agent Memory runs (using canonical histories/queries, history-builds provenance,
    and retrieved contexts from query-results or query_execution.json)
  - Competitor runs (using canonical histories/queries and evidence-*.json hits)

Zero LLM calls: every diagnosis label is reproducible and backed by concrete evidence
(gold event persistence, Top-K rank, timestamp presence in prompt text, and answer text).
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any, Callable, Mapping, Sequence

FAILURE_TAXONOMY: dict[str, dict[str, str]] = {
    "passed": {
        "label": "通过",
        "tone": "pass",
        "description": "本题已通过（或满分）。",
    },
    "runtime_error": {
        "label": "运行异常",
        "tone": "fail",
        "description": "检索、作答或判分阶段出现异常、超时或依赖缺失，未完成评测。",
    },
    "extraction_loss": {
        "label": "写入/抽取丢失",
        "tone": "fail",
        "description": "标准证据在记忆写入/抽取阶段未落库，导致检索阶段无法召回。",
    },
    "retrieval_miss": {
        "label": "检索未召回",
        "tone": "fail",
        "description": "标准证据未进入 Top K 召回列表，作答模型看不到关键事实。",
    },
    "partial_retrieval": {
        "label": "证据召回不全",
        "tone": "warn",
        "description": "多条标准证据仅召回部分，缺少拼出完整答案所需的其余事实。",
    },
    "metadata_loss": {
        "label": "召回缺时间/元信息",
        "tone": "warn",
        "description": "标准证据已进入 Top K，但送入作答模型的文本缺失时间/日期等关键元信息。",
    },
    "judge_error_suspect": {
        "label": "疑似判分误判",
        "tone": "warn",
        "description": "标准证据已召回且模型回答中已包含标准答案核心内容，疑似判分过于严格或误判。",
    },
    "answer_reasoning_error": {
        "label": "证据齐全但作答出错",
        "tone": "warn",
        "description": "标准证据均已召回进 Top K，但作答模型未能正确提取或推理出答案。",
    },
    "unattributed_error": {
        "label": "待人工复核",
        "tone": "neutral",
        "description": "本题缺少金标证据定位信息，请展开题干、作答与召回片段人工复核。",
    },
}

FAILURE_DISPLAY_ORDER = (
    "runtime_error",
    "extraction_loss",
    "retrieval_miss",
    "partial_retrieval",
    "metadata_loss",
    "answer_reasoning_error",
    "judge_error_suspect",
    "unattributed_error",
)

_TEMPORAL_QUESTION_RE = re.compile(
    r"\b(when|what date|which date|what year|which year|what month|which month|"
    r"how long ago|how many days|how many weeks|how many months|how many years|"
    r"what day|which day|before or after|earlier or later)\b|"
    r"(什么时候|哪一天|哪一年|哪个月|几号|几点|多久前|几天前|日期|时间)",
    re.IGNORECASE,
)

_DATE_IN_TEXT_RE = re.compile(
    r"(?:"
    r"\b(?:19|20)\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?\b"
    r"|\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*,?\s+(?:19|20)\d{2}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+(?:19|20)\d{2}\b"
    r"|\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+(?:19|20)\d{2}\b"
    r"|\b(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"
    r"|\[\s*(?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}[^\]]*\]"
    r")",
    re.IGNORECASE,
)

_REFUSAL_RE = re.compile(
    r"\b(cannot determine|cannot be determined|not mentioned|no information|"
    r"insufficient information|unable to determine|don't know|do not know|"
    r"not provided|not specified|no record|not found)\b|"
    r"(无法确定|没有提及|未提及|信息不足|无法回答|没有相关记录)",
    re.IGNORECASE,
)

_SPEAKER_PREFIX_RE = re.compile(r"^(?:\[[^\]]+\]\s*|(?:user|assistant)\s*:\s*)+", re.I)
_WORD_RE = re.compile(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", re.I)
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "have",
        "has",
        "had",
        "was",
        "were",
        "are",
        "been",
        "being",
        "you",
        "your",
        "they",
        "their",
        "them",
        "she",
        "her",
        "his",
        "him",
        "our",
        "about",
        "into",
        "just",
        "like",
        "what",
        "when",
        "where",
        "which",
        "really",
        "very",
        "some",
        "more",
        "also",
        "then",
        "than",
        "there",
        "here",
        "well",
        "yeah",
        "hey",
        "thanks",
        "thank",
        "good",
        "great",
        "know",
        "think",
    }
)


def failure_label(code: str) -> str:
    return FAILURE_TAXONOMY.get(code, FAILURE_TAXONOMY["unattributed_error"])["label"]


def failure_tone(code: str) -> str:
    return FAILURE_TAXONOMY.get(code, FAILURE_TAXONOMY["unattributed_error"])["tone"]


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _clean_text(text: Any, *, sanitize: Callable[[str], str], limit: int = 500) -> str:
    if text is None:
        return ""
    return _clip(sanitize(str(text).strip()), limit)


def _normalize_for_match(text: str) -> str:
    cleaned = _SPEAKER_PREFIX_RE.sub("", text.strip())
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _content_tokens(text: str) -> set[str]:
    return {
        tok.lower() for tok in _WORD_RE.findall(text) if tok.lower() not in _STOPWORDS
    }


def _text_matches_gold(hit_content: str, gold_text: str) -> bool:
    """Fuzzy/substring match for competitors lacking explicit event_id provenance."""
    gold_norm = _normalize_for_match(gold_text)
    hit_norm = re.sub(r"\s+", " ", hit_content.strip()).lower()
    if not gold_norm or not hit_norm:
        return False
    if len(gold_norm) >= 18 and gold_norm in hit_norm:
        return True
    # Check 60-char core slice of gold text (handles minor prefix/caption stripping)
    if len(gold_norm) >= 32 and gold_norm[:60] in hit_norm:
        return True
    gold_tokens = _content_tokens(gold_norm)
    if len(gold_tokens) < 4:
        return len(gold_norm) >= 8 and gold_norm in hit_norm
    hit_tokens = _content_tokens(hit_norm)
    overlap = len(gold_tokens & hit_tokens)
    return overlap >= max(4, int(len(gold_tokens) * 0.65))


def _has_date_in_text(text: str) -> bool:
    return bool(_DATE_IN_TEXT_RE.search(text or ""))


def _is_temporal_question(
    canonical_family: str,
    raw_family: str,
    question: str,
    reference_answers: Sequence[str],
) -> bool:
    if canonical_family == "temporal_reasoning":
        return True
    if "temporal" in (raw_family or "").lower():
        return True
    if _TEMPORAL_QUESTION_RE.search(question or ""):
        return True
    if any(_has_date_in_text(ans) for ans in reference_answers):
        return True
    return False


def _safe_rank(value: Any, *, fallback: int) -> int:
    if isinstance(value, bool) or value is None:
        return fallback
    if isinstance(value, int):
        return value if value > 0 else fallback
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or value <= 0:
            return fallback
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            parsed = int(text)
            return parsed if parsed > 0 else fallback
    return fallback


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        return [str(x) for x in value if x is not None and str(x).strip()]
    return []


def _answer_contains_reference(
    model_answer: str, reference_answers: Sequence[str]
) -> bool:
    """Conservative check for suspected judge false-negatives."""
    if not model_answer or not reference_answers:
        return False
    ans_norm = re.sub(r"\s+", " ", model_answer).strip().lower()
    if _REFUSAL_RE.search(ans_norm):
        return False
    for ref in reference_answers:
        ref_norm = re.sub(r"\s+", " ", str(ref)).strip().lower()
        if len(ref_norm) < 4:
            continue
        if (
            ref_norm.isascii()
            and re.match(r"^[a-z0-9]", ref_norm)
            and re.search(r"[a-z0-9]$", ref_norm)
        ):
            if re.search(rf"\b{re.escape(ref_norm)}\b", ans_norm):
                return True
        elif ref_norm in ans_norm:
            return True
    return False


def extract_gold_events(
    history_doc: Mapping[str, Any] | None,
    evidence_event_ids: Sequence[str],
    answer_session_ids: Sequence[str],
    *,
    sanitize: Callable[[str], str] = lambda s: s,
) -> tuple[dict[str, Any], ...]:
    """Resolve canonical gold evidence events (or session previews) from history fixture."""
    history_obj = (
        history_doc.get("history") if isinstance(history_doc, Mapping) else None
    )
    raw_events = history_obj.get("events") if isinstance(history_obj, Mapping) else None
    events = raw_events if isinstance(raw_events, (list, tuple)) else ()
    by_event_id: dict[str, Mapping[str, Any]] = {}
    by_session_id: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        eid = str(ev.get("event_id") or "")
        sid = str(ev.get("session_id") or "")
        if eid:
            by_event_id[eid] = ev
        if sid:
            by_session_id[sid].append(ev)

    gold: list[dict[str, Any]] = []
    if evidence_event_ids:
        for eid in evidence_event_ids:
            ev = by_event_id.get(str(eid))
            if ev is not None:
                ev_meta = (
                    ev.get("metadata")
                    if isinstance(ev.get("metadata"), Mapping)
                    else {}
                )
                raw_text = ev.get("content")
                if raw_text is None or raw_text == "":
                    raw_text = ev.get("text")
                gold.append(
                    {
                        "kind": "event",
                        "event_id": str(eid),
                        "session_id": str(ev.get("session_id") or ""),
                        "timestamp": str(ev.get("timestamp") or ""),
                        "speaker": str(
                            ev_meta.get("speaker")
                            or ev.get("speaker")
                            or ev.get("role")
                            or ""
                        ),
                        "text": _clean_text(raw_text, sanitize=sanitize, limit=500),
                    }
                )
            else:
                gold.append(
                    {
                        "kind": "event",
                        "event_id": str(eid),
                        "session_id": "",
                        "timestamp": "",
                        "speaker": "",
                        "text": "",
                    }
                )
    elif answer_session_ids:
        for sid in answer_session_ids:
            sess_events = by_session_id.get(str(sid)) or []
            first_ts = next(
                (
                    str(e.get("timestamp") or "")
                    for e in sess_events
                    if e.get("timestamp")
                ),
                "",
            )
            preview_parts = []
            turn_texts: list[str] = []
            for idx_e, e in enumerate(sess_events):
                e_meta = (
                    e.get("metadata") if isinstance(e.get("metadata"), Mapping) else {}
                )
                sp = str(
                    e_meta.get("speaker") or e.get("speaker") or e.get("role") or ""
                )
                txt = str(e.get("content") or e.get("text") or "").strip()
                if txt:
                    sanitized_turn = sanitize(txt)
                    turn_texts.append(sanitized_turn)
                    if idx_e < 3:
                        preview_parts.append(
                            f"{sp}: {sanitized_turn}" if sp else sanitized_turn
                        )
            gold.append(
                {
                    "kind": "session",
                    "event_id": "",
                    "session_id": str(sid),
                    "timestamp": first_ts,
                    "speaker": "",
                    "text": _clip(" | ".join(preview_parts), 500),
                    "session_event_ids": [
                        str(e.get("event_id")) for e in sess_events if e.get("event_id")
                    ],
                    "session_turn_texts": turn_texts,
                }
            )
    return tuple(gold)


def extract_history_build_index(
    history_build_doc: Mapping[str, Any] | None,
    *,
    sanitize: Callable[[str], str] = lambda s: s,
) -> dict[str, Any]:
    """Build event_id -> persisted_units and unit_id -> metadata indexes from history-builds.

    Resolves provenance / source_ref chains recursively (matching canonical_job_worker._provenance_index)
    so merged or evolved units under infer=true still trace back to their originating event_ids.
    """
    if not isinstance(history_build_doc, Mapping):
        return {"has_build": False, "units_by_id": {}, "units_by_event": {}}

    units_by_id: dict[str, dict[str, Any]] = {}
    raw_units_by_id: dict[str, Mapping[str, Any]] = {}
    raw_persisted = history_build_doc.get("persisted_units")
    for unit in raw_persisted if isinstance(raw_persisted, (list, tuple)) else ():
        if not isinstance(unit, Mapping):
            continue
        uid = str(unit.get("id") or "")
        if not uid:
            continue
        raw_units_by_id[uid] = unit
        segments = unit.get("segments")
        content_parts = [
            str(seg.get("content") or "").strip()
            for seg in (segments if isinstance(segments, (list, tuple)) else ())
            if isinstance(seg, Mapping) and str(seg.get("content") or "").strip()
        ]
        temporal = (
            unit.get("temporal") if isinstance(unit.get("temporal"), Mapping) else {}
        )
        sys_meta = (
            unit.get("system_metadata")
            if isinstance(unit.get("system_metadata"), Mapping)
            else {}
        )
        ts = str(
            temporal.get("t_event")
            or temporal.get("t_message")
            or sys_meta.get("timestamp")
            or ""
        )
        units_by_id[uid] = {
            "unit_id": uid,
            "content": _clean_text(
                " ".join(content_parts), sanitize=sanitize, limit=400
            ),
            "timestamp": ts,
            "speaker": str(sys_meta.get("speaker") or ""),
            "session_id": str(sys_meta.get("session_id") or ""),
            "turn_id": str(sys_meta.get("turn_id") or ""),
        }

    # Invert key2ids (event_id -> [unit_id, ...]) into direct unit_id -> {event_id, ...}
    direct_events_by_unit: dict[str, set[str]] = defaultdict(set)
    key2ids = history_build_doc.get("key2ids")
    if isinstance(key2ids, Mapping):
        for eid, uids in key2ids.items():
            for uid in _as_str_list(uids):
                direct_events_by_unit[uid].add(str(eid))

    # Recursively resolve provenance / source_ref chains with cycle guard
    resolved_events_by_unit: dict[str, tuple[str, ...]] = {}

    def _resolve_events(uid: str, visited: frozenset[str]) -> tuple[str, ...]:
        if uid in visited:
            return ()
        if uid in resolved_events_by_unit:
            return resolved_events_by_unit[uid]
        raw_u = raw_units_by_id.get(uid)
        sources: set[str] = set()
        if isinstance(raw_u, Mapping):
            parents = _as_str_list(raw_u.get("provenance"))
            src_ref = raw_u.get("source_ref")
            if isinstance(src_ref, str) and src_ref.strip():
                parents.append(src_ref.strip())
            next_visited = visited | {uid}
            for parent in parents:
                sources.update(_resolve_events(parent, next_visited))
        sources.update(direct_events_by_unit.get(uid, ()))
        return tuple(sorted(sources))

    for uid in raw_units_by_id.keys() | direct_events_by_unit.keys():
        resolved_events_by_unit[uid] = _resolve_events(uid, frozenset())

    units_by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_event_units: dict[str, set[str]] = defaultdict(set)
    for uid, info in units_by_id.items():
        for eid in resolved_events_by_unit.get(uid, ()):
            if uid not in seen_event_units[eid]:
                seen_event_units[eid].add(uid)
                units_by_event[eid].append(info)

    return {
        "has_build": True,
        "units_by_id": units_by_id,
        "units_by_event": dict(units_by_event),
    }


def normalize_agent_memory_contexts(
    ranked_items: Sequence[Mapping[str, Any]],
    *,
    events_by_item: Sequence[Sequence[str]] = (),
    sessions_by_item: Sequence[Sequence[str]] = (),
    units_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    top_k: int | None = None,
    sanitize: Callable[[str], str] = lambda s: s,
    keep_full_content: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Convert ranked_items / retrieved_contexts into uniform compact records."""
    limit = top_k if top_k is not None else len(ranked_items)
    rows: list[dict[str, Any]] = []
    for idx, item in enumerate(ranked_items[:limit], start=1):
        if not isinstance(item, Mapping):
            continue
        uid = str(item.get("unit_id") or item.get("native_id") or item.get("id") or "")
        sys_meta = (
            item.get("system_metadata")
            if isinstance(item.get("system_metadata"), Mapping)
            else {}
        )
        unit_info = (units_by_id or {}).get(uid, {})
        raw_ts = (
            item.get("timestamp")
            or sys_meta.get("t_event")
            or sys_meta.get("t_message")
            or sys_meta.get("timestamp")
            or unit_info.get("timestamp")
            or ""
        )
        if "event_ids" in item:
            ev_ids = _as_str_list(item.get("event_ids"))
        elif idx - 1 < len(events_by_item) and _as_str_list(events_by_item[idx - 1]):
            ev_ids = _as_str_list(events_by_item[idx - 1])
        elif "source_event_ids" in item:
            ev_ids = _as_str_list(item.get("source_event_ids"))
        else:
            ev_ids = []
        if "session_ids" in item:
            sess_ids = _as_str_list(item.get("session_ids"))
        elif idx - 1 < len(sessions_by_item) and _as_str_list(
            sessions_by_item[idx - 1]
        ):
            sess_ids = _as_str_list(sessions_by_item[idx - 1])
        elif "source_session_ids" in item:
            sess_ids = _as_str_list(item.get("source_session_ids"))
        else:
            sess_ids = []
        score = item.get("score")
        raw_content = sanitize(str(item.get("content") or "").strip())
        rec: dict[str, Any] = {
            "rank": _safe_rank(item.get("rank"), fallback=idx),
            "unit_id": uid,
            "score": round(float(score), 6)
            if isinstance(score, (int, float))
            and not isinstance(score, bool)
            and math.isfinite(float(score))
            else None,
            "timestamp": str(raw_ts),
            "speaker": str(
                item.get("speaker")
                or sys_meta.get("speaker")
                or unit_info.get("speaker")
                or ""
            ),
            "session_id": str(
                item.get("session_id")
                or sys_meta.get("session_id")
                or (sess_ids[0] if sess_ids else "")
                or unit_info.get("session_id")
                or ""
            ),
            "event_ids": ev_ids,
            "session_ids": sess_ids,
            "content": _clip(raw_content, 450),
        }
        if keep_full_content:
            rec["_full_content"] = raw_content
        rows.append(rec)
    return tuple(rows)


def normalize_competitor_contexts(
    hits: Sequence[Mapping[str, Any]],
    *,
    top_k: int | None = None,
    sanitize: Callable[[str], str] = lambda s: s,
    keep_full_content: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Convert competitor evidence-*.json hits into uniform compact records."""
    limit = top_k if top_k is not None else len(hits)
    rows: list[dict[str, Any]] = []
    for idx, hit in enumerate(hits[:limit], start=1):
        if not isinstance(hit, Mapping):
            continue
        score = hit.get("score")
        ev_ids = _as_str_list(hit.get("event_ids"))
        sess_ids = _as_str_list(hit.get("session_ids"))
        if hit.get("session_id") and str(hit["session_id"]) not in sess_ids:
            sess_ids.append(str(hit["session_id"]))
        raw_content = sanitize(str(hit.get("content") or "").strip())
        rec: dict[str, Any] = {
            "rank": _safe_rank(hit.get("rank"), fallback=idx),
            "unit_id": str(hit.get("id") or hit.get("unit_id") or ""),
            "score": round(float(score), 6)
            if isinstance(score, (int, float))
            and not isinstance(score, bool)
            and math.isfinite(float(score))
            else None,
            "timestamp": str(hit.get("timestamp") or hit.get("created_at") or ""),
            "speaker": str(hit.get("speaker") or ""),
            "session_id": str(hit.get("session_id") or ""),
            "event_ids": ev_ids,
            "session_ids": sess_ids,
            "content": _clip(raw_content, 450),
        }
        if keep_full_content:
            rec["_full_content"] = raw_content
        rows.append(rec)
    return tuple(rows)


def is_failed_or_imperfect(
    *, status: str, passed: bool | None, score: float | None
) -> bool:
    if status != "succeeded":
        return True
    if passed is False:
        return True
    if passed is True:
        return False
    if score is not None:
        if isinstance(score, bool):
            return not score
        val = float(score)
        if not math.isfinite(val) or val < 1.0 - 1e-6:
            return True
    return False


def diagnose_question(
    *,
    status: str,
    passed: bool | None,
    score: float | None,
    error: str | None,
    top_k: int,
    canonical_family: str,
    raw_family: str,
    question: str,
    reference_answers: Sequence[str],
    model_answer: str,
    gold_events: Sequence[Mapping[str, Any]],
    retrieved_contexts: Sequence[Mapping[str, Any]],
    history_build_index: Mapping[str, Any] | None = None,
    max_contexts_failed: int = 20,
    max_contexts_passed: int = 5,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Compute (evidence_check, diagnosis, compact_retrieved_contexts) for one question cutoff."""
    has_build = bool(
        isinstance(history_build_index, Mapping)
        and history_build_index.get("has_build")
    )
    units_by_event: Mapping[str, Sequence[Mapping[str, Any]]] = (
        history_build_index.get("units_by_event", {}) if has_build else {}
    )

    contexts: list[dict[str, Any]] = []
    for idx, raw_ctx in enumerate(retrieved_contexts[:top_k], start=1):
        if not isinstance(raw_ctx, Mapping):
            continue
        ctx = dict(raw_ctx)
        ctx["rank"] = _safe_rank(ctx.get("rank"), fallback=idx)
        ctx["event_ids"] = _as_str_list(ctx.get("event_ids"))
        ctx["session_ids"] = _as_str_list(ctx.get("session_ids"))
        contexts.append(ctx)

    gold_hit_indices: set[int] = set()
    gold_hit_ranks: set[int] = set()
    gold_items_out: list[dict[str, Any]] = []
    persisted_hits = 0
    retrieved_hits = 0
    gold_with_timestamp_and_retrieved = 0
    gold_retrieved_content_has_date = 0

    for g in gold_events:
        if not isinstance(g, Mapping):
            continue
        kind = str(g.get("kind") or "event")
        eid = str(g.get("event_id") or "")
        sid = str(g.get("session_id") or "")
        g_ts = str(g.get("timestamp") or "")
        g_text = str(g.get("text") or "")

        # 1. Persistence check (Agent Memory history-builds)
        persisted_in_store: bool | None = None
        persisted_snippets: list[dict[str, str]] = []
        if has_build:
            if kind == "event" and eid:
                matched_units = list(units_by_event.get(eid) or ())
                persisted_in_store = len(matched_units) > 0
                for u in matched_units[:3]:
                    persisted_snippets.append(
                        {
                            "unit_id": str(u.get("unit_id") or ""),
                            "timestamp": str(u.get("timestamp") or ""),
                            "content": str(u.get("content") or ""),
                        }
                    )
            elif kind == "session":
                sess_eids = _as_str_list(g.get("session_event_ids"))
                matched_units = []
                seen_u: set[str] = set()
                for se in sess_eids:
                    for u in units_by_event.get(se) or ():
                        uid_str = str(u.get("unit_id") or "")
                        if uid_str not in seen_u:
                            seen_u.add(uid_str)
                            matched_units.append(u)
                persisted_in_store = len(matched_units) > 0 if sess_eids else None
                for u in matched_units[:2]:
                    persisted_snippets.append(
                        {
                            "unit_id": str(u.get("unit_id") or ""),
                            "timestamp": str(u.get("timestamp") or ""),
                            "content": str(u.get("content") or ""),
                        }
                    )
        if persisted_in_store is True:
            persisted_hits += 1

        # 2. Retrieval Top-K hit check
        hit_idx: int | None = None
        hit_rank: int | None = None
        hit_content = ""
        hit_match_mode = ""
        for ctx_idx, ctx in enumerate(contexts):
            rank = int(ctx["rank"])
            c_eids = ctx["event_ids"]
            c_sids = ctx["session_ids"]
            c_content = str(ctx.get("_full_content") or ctx.get("content") or "")
            if kind == "event" and eid and eid in c_eids:
                hit_idx = ctx_idx
                hit_rank = rank
                hit_content = c_content
                hit_match_mode = "provenance"
                break
            if (
                kind == "session"
                and sid
                and (sid in c_sids or str(ctx.get("session_id") or "") == sid)
            ):
                hit_idx = ctx_idx
                hit_rank = rank
                hit_content = c_content
                hit_match_mode = "session_provenance"
                break
        if hit_rank is None:
            candidate_texts = (
                _as_str_list(g.get("session_turn_texts"))
                if kind == "session" and g.get("session_turn_texts")
                else ([g_text] if g_text else [])
            )
            if candidate_texts:
                for ctx_idx, ctx in enumerate(contexts):
                    rank = int(ctx["rank"])
                    c_content = str(
                        ctx.get("_full_content") or ctx.get("content") or ""
                    )
                    if any(
                        _text_matches_gold(c_content, cand) for cand in candidate_texts
                    ):
                        hit_idx = ctx_idx
                        hit_rank = rank
                        hit_content = c_content
                        hit_match_mode = "text_overlap"
                        break

        retrieved_in_top_k = hit_rank is not None
        if retrieved_in_top_k and hit_idx is not None:
            retrieved_hits += 1
            gold_hit_indices.add(hit_idx)
            gold_hit_ranks.add(hit_rank)
            if g_ts:
                gold_with_timestamp_and_retrieved += 1
                if _has_date_in_text(hit_content):
                    gold_retrieved_content_has_date += 1

        gold_items_out.append(
            {
                "kind": kind,
                "event_id": eid,
                "session_id": sid,
                "timestamp": g_ts,
                "speaker": str(g.get("speaker") or ""),
                "text": g_text,
                "persisted_in_store": persisted_in_store,
                "persisted_snippets": persisted_snippets,
                "retrieved_in_top_k": retrieved_in_top_k,
                "retrieved_rank": hit_rank,
                "match_mode": hit_match_mode,
                "retrieved_content_has_date": (
                    _has_date_in_text(hit_content) if retrieved_in_top_k else None
                ),
            }
        )

    gold_total = len(gold_items_out)
    evidence_recall = round(retrieved_hits / gold_total, 4) if gold_total > 0 else None
    first_gold_rank = min(gold_hit_ranks) if gold_hit_ranks else None
    gold_content_has_date: bool | None = (
        gold_retrieved_content_has_date > 0
        if gold_with_timestamp_and_retrieved > 0
        else None
    )

    evidence_check = {
        "gold_total": gold_total,
        "persisted_hits": persisted_hits if (has_build and gold_total > 0) else None,
        "retrieved_hits": retrieved_hits if gold_total > 0 else None,
        "evidence_recall_at_k": evidence_recall,
        "first_gold_rank": first_gold_rank,
        "gold_content_has_date": gold_content_has_date,
        "gold_items": gold_items_out,
    }

    # Tag gold hits in contexts, strip transient _full_content, and select compact subset
    for ctx_idx, ctx in enumerate(contexts):
        ctx.pop("_full_content", None)
        ctx["is_gold"] = ctx_idx in gold_hit_indices

    imperfect = is_failed_or_imperfect(status=status, passed=passed, score=score)
    max_keep = max_contexts_failed if imperfect else max_contexts_passed
    compact_contexts: list[dict[str, Any]] = []
    for ctx_idx, ctx in enumerate(contexts):
        if ctx_idx < max_keep or ctx.get("is_gold"):
            compact_contexts.append(ctx)
    compact_contexts.sort(key=lambda c: int(c["rank"]))

    # Deterministic failure diagnosis
    if not imperfect:
        diagnosis = {
            "code": "passed",
            "label": failure_label("passed"),
            "reason": (
                f"通过；标准证据命中 {retrieved_hits}/{gold_total}（最高排第 {first_gold_rank} 位）"
                if gold_total > 0 and first_gold_rank is not None
                else "通过"
            ),
        }
        return evidence_check, diagnosis, compact_contexts

    if status != "succeeded" or error:
        diagnosis = {
            "code": "runtime_error",
            "label": failure_label("runtime_error"),
            "reason": f"执行状态为 {status}" + (f"：{error}" if error else ""),
        }
        return evidence_check, diagnosis, compact_contexts

    if gold_total == 0:
        if _answer_contains_reference(model_answer, reference_answers):
            diagnosis = {
                "code": "judge_error_suspect",
                "label": failure_label("judge_error_suspect"),
                "reason": "回答文本中已包含标准答案核心片段，但自动判分未通过，建议复核判分结果。",
            }
        else:
            diagnosis = {
                "code": "unattributed_error",
                "label": failure_label("unattributed_error"),
                "reason": "该题未标注金标证据 ID，请结合下方模型作答与 Top K 召回内容人工复核。",
            }
        return evidence_check, diagnosis, compact_contexts

    # Gold-annotated failure paths
    missing_persisted = [
        item["event_id"] or item["session_id"]
        for item in gold_items_out
        if item["persisted_in_store"] is False
    ]
    missing_retrieved = [
        item["event_id"] or item["session_id"]
        for item in gold_items_out
        if not item["retrieved_in_top_k"]
    ]
    hit_ids_str = "、".join(
        f"{item['event_id'] or item['session_id']}(#{item['retrieved_rank']})"
        for item in gold_items_out
        if item["retrieved_in_top_k"]
    )

    if retrieved_hits == 0:
        if has_build and missing_persisted and len(missing_persisted) == gold_total:
            diagnosis = {
                "code": "extraction_loss",
                "label": failure_label("extraction_loss"),
                "reason": (
                    f"标准证据（{'、'.join(missing_persisted)}）在记忆写入/抽取阶段未落库，"
                    f"导致检索阶段无法召回。"
                ),
            }
        else:
            store_note = (
                f"已入库 {persisted_hits}/{gold_total} 条，" if has_build else ""
            )
            diagnosis = {
                "code": "retrieval_miss",
                "label": failure_label("retrieval_miss"),
                "reason": (
                    f"{store_note}标准证据（{'、'.join(missing_retrieved)}）均未进入 Top {top_k} 召回结果。"
                ),
            }
        return evidence_check, diagnosis, compact_contexts

    if retrieved_hits < gold_total:
        extra = (
            f"（其中 {'、'.join(missing_persisted)} 写入阶段未落库）"
            if has_build and missing_persisted
            else ""
        )
        diagnosis = {
            "code": "partial_retrieval",
            "label": failure_label("partial_retrieval"),
            "reason": (
                f"多证据题仅召回 {retrieved_hits}/{gold_total} 条：已命中 {hit_ids_str}，"
                f"缺失 {'、'.join(missing_retrieved)}{extra}。"
            ),
        }
        return evidence_check, diagnosis, compact_contexts

    # All gold evidence retrieved in Top K!
    is_temporal = _is_temporal_question(
        canonical_family, raw_family, question, reference_answers
    )
    if (
        is_temporal
        and gold_with_timestamp_and_retrieved > 0
        and gold_retrieved_content_has_date == 0
    ):
        ts_samples = "、".join(
            sorted({item["timestamp"] for item in gold_items_out if item["timestamp"]})
        )
        diagnosis = {
            "code": "metadata_loss",
            "label": failure_label("metadata_loss"),
            "reason": (
                f"标准证据已进入 Top {top_k}（{hit_ids_str}，原始时间：{ts_samples}），"
                f"但送入作答模型的文本中缺失日期/时间戳信息。"
            ),
        }
        return evidence_check, diagnosis, compact_contexts

    if _answer_contains_reference(model_answer, reference_answers):
        diagnosis = {
            "code": "judge_error_suspect",
            "label": failure_label("judge_error_suspect"),
            "reason": (
                f"标准证据已全部召回（{hit_ids_str}）且作答中出现标准答案核心内容，但判分未通过，建议复核判分。"
            ),
        }
        return evidence_check, diagnosis, compact_contexts

    diagnosis = {
        "code": "answer_reasoning_error",
        "label": failure_label("answer_reasoning_error"),
        "reason": (
            f"标准证据已全部进入 Top {top_k}（{hit_ids_str}），但作答模型未能给出正确结论。"
        ),
    }
    return evidence_check, diagnosis, compact_contexts


def summarize_failure_diagnoses(
    question_rows: Sequence[Mapping[str, Any]],
    *,
    primary_cutoff: int,
) -> dict[str, Any]:
    """Aggregate root-cause failure counts and Evidence Recall@K at the primary cutoff."""
    primary_rows = [
        q
        for q in question_rows
        if q.get("is_primary_cutoff")
        or (q.get("is_primary_cutoff") is None and q.get("top_k") == primary_cutoff)
    ]
    counts: Counter[str] = Counter()
    qids_by_code: dict[str, list[str]] = defaultdict(list)
    failed_count = 0
    gold_recalls: list[float] = []
    gold_hit_full = 0

    for row in primary_rows:
        ev = (
            row.get("evidence_check")
            if isinstance(row.get("evidence_check"), Mapping)
            else {}
        )
        if ev.get("evidence_recall_at_k") is not None:
            r = float(ev["evidence_recall_at_k"])
            gold_recalls.append(r)
            if r >= 1.0 - 1e-6:
                gold_hit_full += 1
        diag = row.get("diagnosis") if isinstance(row.get("diagnosis"), Mapping) else {}
        code = str(diag.get("code") or "")
        if code and code != "passed":
            failed_count += 1
            counts[code] += 1
            qids_by_code[code].append(str(row.get("query_id") or ""))

    by_category: list[dict[str, Any]] = []
    seen = set()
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
                "share_percent": round(cnt * 100.0 / failed_count, 2)
                if failed_count > 0
                else 0.0,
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
            round(sum(gold_recalls) * 100.0 / len(gold_recalls), 2)
            if gold_recalls
            else None
        ),
        "by_category": by_category,
    }
