"""Shared pure formatting, escaping, Markdown/HTML table, and telemetry parsing helpers."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any, TypeGuard

from mem_eval.common.repo_url import short_repo_label
from mem_eval.metrics.latency_stats import is_finite_number
from mem_eval_workbench.reporting.theme import TASK_FAMILY_LABELS

_SYSTEM_PARAM_KEY_LABELS: dict[str, str] = {
    "infer": "记忆推理",
    "classifier": "分类器",
    "engine": "记忆引擎",
    "query_rewrite_enabled": "查询改写",
    "schema_temporal_enabled": "时序结构化",
    "feature_arm": "实验分组",
    "adapter": "适配器",
    "recall_paths": "召回路径",
    "rerank_enabled": "重排",
    "stem_english": "英文词干化",
    "neighbour_candidates": "邻居扩展",
    "chunk_size": "分块大小",
    "chunk_overlap": "分块重叠",
    "batch_size": "批大小",
    "embed_max_concurrency": "向量并发数",
    "tokenizer": "分词器",
}

_SYSTEM_PARAM_VAL_LABELS: dict[str, str] = {
    "keyword": "关键词",
    "llm": "大模型",
    "dense": "向量",
}

_METRIC_NAME_LABELS: dict[str, str] = {
    "longmemeval_accuracy": "LongMemEval 准确率",
    "locomo_accuracy": "LoCoMo 准确率",
    "locomo_f1": "LoCoMo F1",
    "beam_rubric_mean": "BEAM 要点均分",
    "beam_rubric_score": "BEAM 要点得分",
    "personamem_mcq_accuracy": "PersonaMem 选择题准确率",
    "personamem_open_ended_narrow_score": "PersonaMem 开放题得分",
    "groupmembench_accuracy": "GroupMemBench 准确率",
    "halumem_accuracy": "HaluMem 准确率",
    "lifebench_zh_score_points_ratio": "LifeBench 中文要点得分",
    "perltqa_zh_accuracy": "PerLTQA 中文准确率",
    "timlmembench_zh_accuracy": "TimlMemBench 中文准确率",
    "accuracy": "准确率",
    "llm_judge_accuracy": "大模型判分准确率",
}

_CACHE_MODE_LABELS: dict[str, str] = {
    "read_write": "读写缓存",
    "read-write": "读写缓存",
    "read_only": "只读缓存",
    "read-only": "只读缓存",
    "bypass": "关闭（直连）",
    "off": "关闭",
    "disabled": "关闭",
}

_LLM_STAGE_LABELS: dict[str, str] = {
    "extract": "记忆抽取",
    "dedup.single": "单条去重",
    "dedup.batch": "批量去重",
    "merge": "记忆合并",
    "query_rewrite": "查询改写",
    "retrieval": "记忆检索",
    "answer": "答案生成",
    "judge": "自动判分",
    "classify": "意图分类",
    "classifier": "意图分类",
}

_QUESTION_STATUS_LABELS: dict[str, str] = {
    "succeeded": "完成",
    "failed": "失败",
    "blocked": "阻塞",
    "missing": "缺失",
}

_FINAL_ANSWER_LABEL_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s*)?(?:\*\*)?"
    r"(?:final\s+answer|answer|最终答案|答案)(?:\*\*)?\s*[:：][ \t]*",
    re.IGNORECASE,
)
_HEX_HASH_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{24,}$")
_INLINE_BOLD_RE = re.compile(r"\*\*([^\n*][^\n]*?)\*\*")
_SUBJECT_LABEL_RE = re.compile(r"^(.+?)\s*\(([^)]+)\)(.*)$")
_ISO_DATE_PREFIX_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def as_dict(value: Any) -> Mapping[str, Any]:
    """Return ``value`` if it is a Mapping, else an empty dict."""
    return value if isinstance(value, Mapping) else {}


def is_strict_int(value: Any) -> TypeGuard[int]:
    """Return True for non-boolean integers."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_strict_number(value: Any) -> TypeGuard[int | float]:
    """Return True for finite non-boolean numeric values."""
    return is_finite_number(value)


def parse_optional_int(value: Any) -> int | None:
    """Parse an integer from int, integer float, or digit string; return None otherwise."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def round_opt(value: float | None, digits: int = 4) -> float | None:
    """Round a finite number to ``digits`` decimals, or return None."""
    if value is None or isinstance(value, bool):
        return None
    val = float(value)
    if not math.isfinite(val):
        return None
    return round(val, digits)


def redact_public_text(value: str | None) -> str:
    """Redact API keys and SSN-like patterns from public report text."""
    if not value:
        return ""
    text = re.sub(r"(?i)api_key:\s*[^ .\n]+", "API key", str(value))
    text = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "[redacted]", text)
    return re.sub(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", "•••-••-••••", text)


def fmt_num(value: Any, *, digits: int = 2) -> str:
    """Format a number for human display with thousands separators."""
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "—"
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.{digits}f}"
    return str(value)


def fmt_pct(value: Any, *, signed: bool = False) -> str:
    """Format a percentage with optional leading plus sign."""
    if not is_finite_number(value):
        return "—"
    val = float(value)
    prefix = "+" if signed and val > 0 else ""
    return f"{prefix}{val:.2f}%"


def fmt_toggle(value: Any) -> str:
    """Format boolean/toggle flags in Chinese."""
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return "开启"
    if text in {"0", "false", "no", "off"}:
        return "关闭"
    return "开启" if bool(value) else "关闭"


def fmt_cache_mode(mode: Any) -> str:
    """Translate cache policy mode identifiers to display labels."""
    text = str(mode or "").strip()
    return _CACHE_MODE_LABELS.get(text, text) if text else "—"


def fmt_task_family(family: Any) -> str:
    """Translate canonical task family slugs to Chinese labels."""
    text = str(family or "").strip()
    return TASK_FAMILY_LABELS.get(text, text) if text else "—"


def fmt_metric_name(metric: Any) -> str:
    """Translate canonical metric names to readable labels."""
    text = str(metric or "").strip()
    return _METRIC_NAME_LABELS.get(text, text) if text else "—"


def fmt_question_status(status: Any) -> str:
    """Translate question execution status codes."""
    text = str(status or "").strip()
    return _QUESTION_STATUS_LABELS.get(text, text) if text else "—"


def fmt_llm_stage(stage: str) -> str:
    """Translate LLM stage codes."""
    return _LLM_STAGE_LABELS.get(stage, stage)


def fmt_system_params(params: Mapping[str, Any] | None) -> str:
    """Render system parameter dict as a concise semicolon-separated string."""
    if not params:
        return "默认配置"
    parts: list[str] = []
    for key in sorted(params):
        label = _SYSTEM_PARAM_KEY_LABELS.get(key, key)
        val = params[key]
        if isinstance(val, bool):
            val_text = "开启" if val else "关闭"
        elif isinstance(val, (list, tuple)):
            val_text = (
                " / ".join(_SYSTEM_PARAM_VAL_LABELS.get(str(x), str(x)) for x in val)
                if val
                else "无"
            )
        elif val is None or val == "":
            val_text = "—"
        else:
            val_text = _SYSTEM_PARAM_VAL_LABELS.get(str(val), str(val))
        parts.append(f"{label}：{val_text}")
    return "；".join(parts)


def fmt_evidence_hit(ev: Mapping[str, Any] | None) -> str:
    """Format evidence hit summary ``hits/total (#rank)``."""
    if not isinstance(ev, Mapping) or not ev.get("gold_total"):
        return "—"
    hits = ev.get("retrieved_hits")
    total = ev.get("gold_total")
    rank = ev.get("first_gold_rank")
    if hits is None:
        return "—"
    return f"{hits}/{total} (#{rank})" if rank is not None else f"{hits}/{total}"


def fmt_embed_digest(digest: Any) -> str:
    """Compact an embedding digest or model identifier for display."""
    text = str(digest or "").strip()
    if not text:
        return "—"
    if _HEX_HASH_RE.match(text):
        return text[:16]
    return text[:48] + "…" if len(text) > 48 else text


def extract_final_answer(model_answer: str) -> tuple[str, bool]:
    """Return ``(final_answer_text, has_cot_process)`` from a raw model answer."""
    text = (model_answer or "").strip()
    if not text:
        return "", False
    for match in reversed(list(_FINAL_ANSWER_LABEL_RE.finditer(text))):
        tail = text[match.end() :].strip()
        if tail:
            has_cot = match.start() > 20 or len(text) > len(tail) + 40
            return tail, has_cot
    return text, False


def render_inline_bold_html(text: str) -> str:
    """Escape untrusted text first, then safely render ``**bold**`` spans."""
    return _INLINE_BOLD_RE.sub(r"<strong>\1</strong>", escape(str(text or "")))


def texts_identical_ignoring_ws(left: str, right: str) -> bool:
    """Return True when two non-empty strings match modulo whitespace."""
    norm_a = re.sub(r"\s+", "", str(left or ""))
    norm_b = re.sub(r"\s+", "", str(right or ""))
    return bool(norm_a) and norm_a == norm_b


def question_time_label(source_id: str) -> str:
    """Return dataset-appropriate timestamp label."""
    return "会话起始时间" if source_id == "locomo_refined" else "提问时间"


def context_already_has_timestamp(ts: str, content: str) -> bool:
    """Return True when ``content`` already begins with the ISO date from ``ts``."""
    ts_str = str(ts or "").strip()
    if not ts_str:
        return False
    match = _ISO_DATE_PREFIX_RE.search(ts_str)
    if not match:
        return False
    return match.group(1) in str(content or "").lstrip()[:48]


def split_subject_label(label: str) -> tuple[str, str]:
    """Split ``'Subject Name (config_group)'`` into ``(main, sub)``."""
    text = str(label or "").strip()
    match = _SUBJECT_LABEL_RE.match(text)
    if not match:
        return text, ""
    main = match.group(1).strip()
    sub = match.group(2).strip()
    tail = match.group(3).strip()
    if tail:
        sub = f"{sub} {tail}"
    return main, sub


def subject_th_html(label: str, *, extra_class: str = "") -> str:
    """Render a two-tier subject table header ``<th>``."""
    main, sub = split_subject_label(label)
    cls = f"col-subj {extra_class}".strip()
    sub_html = f'<div class="th-sub">{escape(sub)}</div>' if sub else ""
    return f'<th class="{cls}"><div class="th-main">{escape(main)}</div>{sub_html}</th>'


def md_escape(value: Any) -> str:
    """Escape pipe and newline characters for Markdown table cells."""
    return str(value).replace("|", "\\|").replace("\n", " ")


def md_cell(value: Any) -> str:
    """Escape None, pipe, and CR/LF for Markdown table cells."""
    text = "—" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    """Render a GFM Markdown table as a list of lines."""
    lines = [
        "| " + " | ".join(md_escape(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(md_escape(cell) for cell in row) + " |")
    return lines


def md_code_fence(text: str, lang: str = "text") -> list[str]:
    """Wrap ``text`` in a Markdown fenced code block safe against inner backticks."""
    runs = re.findall(r"`+", text or "")
    fence = "`" * max(3, max((len(r) for r in runs), default=0) + 1)
    return [f"{fence}{lang}", text, fence]


def md_inline(value: Any) -> str:
    """Sanitize inline text embedded inside HTML-in-Markdown blocks."""
    return escape(re.sub(r"[\r\n]+", " ", str(value or "")).strip(), quote=False)


def fmt_ret_cache_tag(state: Any) -> str:
    """Compact tag for retrieval cache state."""
    return {"cold": "冷", "warm": "暖", "local_only": "本地"}.get(str(state or "").strip(), "")


def fmt_ret_cache_label(state: Any) -> str:
    """Readable label for retrieval cache state."""
    return {
        "cold": "冷请求",
        "warm": "命中缓存",
        "local_only": "纯本地",
    }.get(str(state or "").strip(), "未知")


def row_ret_ms(drow: Mapping[str, Any] | None) -> float | None:
    """Extract retrieval latency in ms from a Section 5 duration row."""
    if not isinstance(drow, Mapping):
        return None
    if is_finite_number(drow.get("retrieval_ms")):
        return float(drow["retrieval_ms"])
    st = as_dict(drow.get("stages_seconds"))
    if is_finite_number(st.get("retrieval")):
        return float(st["retrieval"]) * 1000.0
    return None


def retrieval_sort_key(row: Mapping[str, Any]) -> float:
    elapsed = row_ret_ms(row)
    return elapsed if elapsed is not None else -1.0


def row_user_e2e_s(drow: Mapping[str, Any] | None) -> float | None:
    """Extract User E2E latency in seconds from a Section 5 duration row."""
    if not isinstance(drow, Mapping):
        return None
    if is_finite_number(drow.get("user_e2e_seconds")):
        return float(drow["user_e2e_seconds"])
    st = as_dict(drow.get("stages_seconds"))
    if is_finite_number(st.get("retrieval")) and is_finite_number(st.get("answer")):
        return float(st["retrieval"]) + float(st["answer"])
    return None


def tok_actual_val(mapping: Mapping[str, Any] | None, key: str = "total_tokens") -> float:
    """Extract actual token metric from a bucket mapping."""
    if not isinstance(mapping, Mapping):
        return 0.0
    return float(mapping[key]) if is_finite_number(mapping.get(key)) else 0.0


def tok_logical_val(
    mapping: Mapping[str, Any] | None,
    logical_key: str = "logical_total_tokens",
    fallback_key: str = "total_tokens",
) -> float:
    """Extract logical (including cache-hit) token metric with actual fallback."""
    if not isinstance(mapping, Mapping):
        return 0.0
    if is_finite_number(mapping.get(logical_key)):
        return float(mapping[logical_key])
    if is_finite_number(mapping.get(fallback_key)):
        return float(mapping[fallback_key])
    return 0.0


def fmt_actual_logical(actual: Any, logical: Any) -> str:
    """Format ``actual / logical`` token pair."""
    return f"{fmt_num(actual)} / {fmt_num(logical)}"


def top_token_sort_key(row: Mapping[str, Any]) -> tuple[float, float, float, float]:
    """Canonical sort key for top token-consuming questions."""
    return (
        tok_logical_val(row, "query_llm_logical_total_tokens", "query_llm_total_tokens"),
        tok_actual_val(row, "query_llm_total_tokens"),
        tok_logical_val(row, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"),
        tok_actual_val(row, "allocated_llm_total_tokens"),
    )


def format_code_source_label(s1: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(short_badge_text, full_meta_text)`` for repo + ref + short commit."""
    repo_url = str(s1.get("sut_repo") or s1.get("repository") or "").strip()
    repo_label = short_repo_label(repo_url)
    ref = str(s1.get("ref") or s1.get("sut_branch") or "").strip()
    if not ref and s1.get("sut_mr"):
        ref = f"PR#{s1['sut_mr']}"
    commit = str(s1.get("commit") or "").strip()
    short_commit = commit[:8] if commit else ""
    badge = f"{repo_label} @ {ref}" if repo_label and ref else (ref or repo_label)
    meta = f"{badge} ({short_commit})" if (badge and short_commit) else (badge or short_commit)
    return badge, meta
