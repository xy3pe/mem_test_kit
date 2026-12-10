"""Failure taxonomy constants, text normalization, temporal & reference match helpers."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from typing import Any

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

FAILURE_DISPLAY_ORDER: tuple[str, ...] = (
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

_SPEAKER_PREFIX_RE = re.compile(r"^(?:\[[^\]]+\]\s*|(?:user|assistant)\s*:\s*)+", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", re.IGNORECASE)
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
    """Return human-readable label for a failure taxonomy code."""
    return FAILURE_TAXONOMY.get(code, FAILURE_TAXONOMY["unattributed_error"])["label"]


def failure_tone(code: str) -> str:
    """Return UI tone ('pass', 'warn', 'fail', 'neutral') for a failure code."""
    return FAILURE_TAXONOMY.get(code, FAILURE_TAXONOMY["unattributed_error"])["tone"]


def clip_text(text: str, limit: int) -> str:
    """Clip ``text`` to ``limit`` characters with trailing ellipsis when truncated."""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def clean_text(text: Any, *, sanitize: Callable[[str], str], limit: int = 500) -> str:
    """Sanitize and clip arbitrary value into displayable text."""
    if text is None:
        return ""
    return clip_text(sanitize(str(text).strip()), limit)


def _normalize_for_match(text: str) -> str:
    cleaned = _SPEAKER_PREFIX_RE.sub("", text.strip())
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _content_tokens(text: str) -> set[str]:
    return {tok.lower() for tok in _WORD_RE.findall(text) if tok.lower() not in _STOPWORDS}


def text_matches_gold(hit_content: str, gold_text: str) -> bool:
    """Fuzzy/substring match for competitors lacking explicit event_id provenance."""
    gold_norm = _normalize_for_match(gold_text)
    hit_norm = re.sub(r"\s+", " ", hit_content.strip()).lower()
    if not gold_norm or not hit_norm:
        return False
    if len(gold_norm) >= 18 and gold_norm in hit_norm:
        return True
    if len(gold_norm) >= 32 and gold_norm[:60] in hit_norm:
        return True
    gold_tokens = _content_tokens(gold_norm)
    if len(gold_tokens) < 4:
        return len(gold_norm) >= 8 and gold_norm in hit_norm
    hit_tokens = _content_tokens(hit_norm)
    overlap = len(gold_tokens & hit_tokens)
    return overlap >= max(4, int(len(gold_tokens) * 0.65))


def has_date_in_text(text: str) -> bool:
    """Return True when ``text`` contains an explicit date/timestamp expression."""
    return bool(_DATE_IN_TEXT_RE.search(text or ""))


def is_temporal_question(
    canonical_family: str,
    raw_family: str,
    question: str,
    reference_answers: Sequence[str],
) -> bool:
    """Return True when a question requires temporal/date grounding."""
    if canonical_family == "temporal_reasoning":
        return True
    if "temporal" in (raw_family or "").lower():
        return True
    if _TEMPORAL_QUESTION_RE.search(question or ""):
        return True
    return any(has_date_in_text(ans) for ans in reference_answers)


def safe_rank(value: Any, *, fallback: int) -> int:
    """Coerce a rank field to a positive int, returning ``fallback`` if invalid."""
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


def as_str_list(value: Any) -> list[str]:
    """Normalize a string or collection into a list of non-empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        return [str(x) for x in value if x is not None and str(x).strip()]
    return []


def answer_contains_reference(model_answer: str, reference_answers: Sequence[str]) -> bool:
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


def is_failed_or_imperfect(*, status: str, passed: bool | None, score: float | None) -> bool:
    """Return True when a cutoff outcome failed, erred, or scored below 1.0."""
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


__all__ = [
    "FAILURE_DISPLAY_ORDER",
    "FAILURE_TAXONOMY",
    "answer_contains_reference",
    "as_str_list",
    "clean_text",
    "clip_text",
    "failure_label",
    "failure_tone",
    "has_date_in_text",
    "is_failed_or_imperfect",
    "is_temporal_question",
    "safe_rank",
    "text_matches_gold",
]
