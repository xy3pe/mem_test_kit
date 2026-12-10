"""LongMemEval dataset adapter parsing ``longmemeval_*.json`` into (seeds, queries)."""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from mem_eval.common.contracts.dataset_types import (
    Dataset,
    DatasetQueryCase,
    DatasetScope,
    DisclosureLevel,
    MemorySeed,
)

_DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
_DEFAULT_DATA = os.path.join(_DATA_DIR, "longmemeval_s_cleaned.json")
_LEGACY_DATA = os.path.join(_DATA_DIR, "longmemeval_s.json")
_DATE_FMT = "%Y/%m/%d (%a) %H:%M"
_GRANULARITIES = frozenset({"turn", "dialogue_turn", "session"})
_SENTENCE_ENDINGS = frozenset("。！？!?；;\n\r")
_SENTENCE_CLOSERS = frozenset("\"'”’）)]}")
_SOFT_BREAKS = frozenset("，,、：: \t")


@dataclass(frozen=True)
class LongMemEvalOptions:
    """Typed configuration for ``LongMemEvalDataset``."""

    samples: Sequence[int] | None = None
    max_questions: int | None = None
    scope_org: str = "longmemeval"
    granularity: Literal["turn", "dialogue_turn", "session"] = "turn"
    top_k: int = 200
    answer_cutoff: int = 50
    answer_cutoffs: Sequence[int] = (50, 200)
    infer: bool = False
    oracle_sessions: bool = False
    dialogue_turn_max_chars: int = 4096

    def __post_init__(self) -> None:
        if self.granularity not in _GRANULARITIES:
            raise ValueError(
                f"LongMemEval granularity must be one of {sorted(_GRANULARITIES)}, "
                f"got {self.granularity!r}"
            )
        if self.top_k <= 0:
            raise ValueError(f"LongMemEval top_k must be positive, got {self.top_k}")
        if self.answer_cutoff <= 0 or self.answer_cutoff > self.top_k:
            raise ValueError(
                "LongMemEval answer_cutoff must be positive and no greater than top_k, "
                f"got {self.answer_cutoff}/{self.top_k}"
            )
        normalized = tuple(dict.fromkeys(self.answer_cutoffs))
        if not normalized or any(c <= 0 or c > self.top_k for c in normalized):
            raise ValueError(
                "LongMemEval answer_cutoffs must be positive and no greater than top_k, "
                f"got {normalized}/{self.top_k}"
            )
        if self.answer_cutoff not in normalized:
            raise ValueError("LongMemEval answer_cutoff must be included in answer_cutoffs")
        if self.max_questions is not None and self.max_questions < 0:
            raise ValueError(
                f"LongMemEval max_questions must be non-negative, got {self.max_questions}"
            )
        if self.dialogue_turn_max_chars <= 0:
            raise ValueError(
                "LongMemEval dialogue_turn_max_chars must be positive, "
                f"got {self.dialogue_turn_max_chars}"
            )
        object.__setattr__(self, "answer_cutoffs", normalized)


@dataclass(frozen=True)
class _IngestGroup:
    start: int
    end: int
    turns: tuple[dict[str, Any], ...]
    suffix: str
    granularity: str


@dataclass(frozen=True)
class _SessionCtx:
    qid: str
    scope: DatasetScope
    sid: str
    key_sid: str
    date_text: str
    base_dt: datetime | None
    answer_sessions: tuple[str, ...]
    qtype: str


def parse_longmemeval_datetime(date_str: str) -> datetime | None:
    """Parse LongMemEval session/question date string into naive datetime, or None."""
    try:
        return datetime.strptime(date_str.strip(), _DATE_FMT)
    except (ValueError, AttributeError):
        return None


def _split_oversized_sentence(sentence: str, max_chars: int) -> list[str]:
    parts: list[str] = []
    remaining = sentence.strip()
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        lower_bound = max_chars // 2
        split_at = max(
            (idx + 1 for idx, ch in enumerate(window) if ch in _SOFT_BREAKS),
            default=0,
        )
        if split_at < lower_bound:
            split_at = max_chars
        part = remaining[:split_at].strip()
        if part:
            parts.append(part)
        remaining = remaining[split_at:].strip()
    if remaining:
        parts.append(remaining)
    return parts


def _bounded_sentences(text: str, max_chars: int) -> list[str]:
    if not text.strip():
        return []
    sentences: list[str] = []
    sentence_start = 0
    index = 0
    while index < len(text):
        char = text[index]
        after_closers = index + 1
        while after_closers < len(text) and text[after_closers] in _SENTENCE_CLOSERS:
            after_closers += 1
        is_period_end = char == "." and (
            after_closers == len(text) or text[after_closers].isspace()
        )
        if char in _SENTENCE_ENDINGS or is_period_end:
            sentence_end = after_closers
            sentence = text[sentence_start:sentence_end].strip()
            if sentence:
                sentences.extend(_split_oversized_sentence(sentence, max_chars))
            sentence_start = sentence_end
            index = sentence_end
            continue
        index += 1
    trailing = text[sentence_start:].strip()
    if trailing:
        sentences.extend(_split_oversized_sentence(trailing, max_chars))
    return sentences


def _dialogue_turns(turns: list[dict[str, Any]]) -> list[tuple[int, int, list[dict[str, Any]]]]:
    grouped: list[tuple[int, int, list[dict[str, Any]]]] = []
    index = 0
    while index < len(turns):
        current = turns[index]
        if not isinstance(current, dict):
            raise ValueError("LongMemEval turn must be a JSON object")
        has_next_assistant = (
            index + 1 < len(turns)
            and isinstance(turns[index + 1], dict)
            and str(turns[index + 1].get("role", "")) == "assistant"
        )
        if str(current.get("role", "")) == "user" and has_next_assistant:
            grouped.append((index, index + 1, [current, turns[index + 1]]))
            index += 2
            continue
        grouped.append((index, index, [current]))
        index += 1
    return grouped


def _sentence_fallback_groups(
    dialogue_turn: list[dict[str, Any]],
    *,
    start: int,
    max_chars: int,
) -> list[_IngestGroup]:
    groups: list[_IngestGroup] = []
    fallback_index = 0
    for relative_index, original in enumerate(dialogue_turn):
        turn_index = start + relative_index
        role = str(original.get("role", "user"))
        role_prefix = f"[{role}]: "
        if max_chars <= len(role_prefix):
            raise ValueError("dialogue_turn_max_chars must exceed the rendered role prefix")
        content_limit = max_chars - len(role_prefix)
        for sentence in _bounded_sentences(str(original.get("content", "")), content_limit):
            synthetic = dict(original)
            synthetic["content"] = sentence
            groups.append(
                _IngestGroup(
                    start=turn_index,
                    end=turn_index,
                    turns=(synthetic,),
                    suffix=f"{start}-{start + len(dialogue_turn) - 1}-sentence-{fallback_index}",
                    granularity="sentence",
                )
            )
            fallback_index += 1
    return groups


class LongMemEvalDataset(Dataset):
    """LongMemEval JSON adapter yielding MemorySeed and DatasetQueryCase records."""

    name = "longmemeval"

    def __init__(
        self,
        path: str = _DEFAULT_DATA,
        options: LongMemEvalOptions | None = None,
        **overrides: Any,
    ) -> None:
        if options is not None and overrides:
            raise ValueError("pass either options or keyword overrides, not both")
        opts = options if options is not None else LongMemEvalOptions(**overrides)
        self._opts = opts
        self._path = self._resolve_path(path)
        self._seeds: list[MemorySeed] = []
        self._queries: list[DatasetQueryCase] = []
        if os.path.exists(self._path):
            self._parse(self._path, opts.samples, opts.max_questions)

    @staticmethod
    def _resolve_path(path: str) -> str:
        if path == _DEFAULT_DATA and not os.path.exists(path) and os.path.exists(_LEGACY_DATA):
            return _LEGACY_DATA
        return path

    @staticmethod
    def _turn_content(turn: Mapping[str, Any]) -> str:
        if not isinstance(turn, Mapping):
            raise ValueError("LongMemEval turn must be a JSON object")
        return f"[{turn.get('role', 'user')}]: {turn.get('content', '')}"

    def _seed_metadata(self, sid: str, role: str, date_text: str) -> dict[str, str]:
        occurred_at = parse_longmemeval_datetime(date_text)
        metadata = {
            "session": sid,
            "role": role,
            "session_date": date_text,
            "observation_date": occurred_at.strftime("%Y-%m-%d") if occurred_at else "",
            "granularity": self._opts.granularity,
        }
        if self._opts.infer:
            metadata["infer"] = "true"
        return metadata

    def _ingest_groups(self, turns: list[dict[str, Any]]) -> list[_IngestGroup]:
        groups: list[_IngestGroup] = []
        for start, end, dialogue_turn in _dialogue_turns(turns):
            rendered = "\n".join(self._turn_content(turn) for turn in dialogue_turn)
            if len(rendered) <= self._opts.dialogue_turn_max_chars:
                groups.append(
                    _IngestGroup(
                        start=start,
                        end=end,
                        turns=tuple(dialogue_turn),
                        suffix=f"{start}-{end}",
                        granularity="dialogue_turn",
                    )
                )
            else:
                groups.extend(
                    _sentence_fallback_groups(
                        dialogue_turn,
                        start=start,
                        max_chars=self._opts.dialogue_turn_max_chars,
                    )
                )
        return groups

    def _ingest_session(
        self,
        ctx: _SessionCtx,
        turns: list[dict[str, Any]],
        session_keys: dict[str, list[str]],
        evidence_keys: set[str],
    ) -> int:
        if self._opts.granularity == "session":
            key = f"{ctx.qid}/{ctx.key_sid}"
            session_keys[ctx.sid].append(key)
            self._seeds.append(
                MemorySeed(
                    key=key,
                    content="\n".join(self._turn_content(turn) for turn in turns),
                    scope=ctx.scope,
                    tags=[ctx.sid],
                    metadata=self._seed_metadata(ctx.sid, "session", ctx.date_text),
                    occurred_at=ctx.base_dt,
                    source_session_id=ctx.sid,
                    answer_session_ids=ctx.answer_sessions,
                    question_type=ctx.qtype,
                )
            )
            if any(bool(turn.get("has_answer")) for turn in turns):
                evidence_keys.add(key)
            return 0

        if self._opts.granularity == "dialogue_turn":
            fallbacks = 0
            for group in self._ingest_groups(turns):
                if group.granularity == "sentence":
                    fallbacks += 1
                key = f"{ctx.qid}/{ctx.key_sid}#{group.suffix}"
                session_keys[ctx.sid].append(key)
                metadata = self._seed_metadata(ctx.sid, group.granularity, ctx.date_text)
                metadata.update(
                    {
                        "turn_start": str(group.start),
                        "turn_end": str(group.end),
                        "turn_roles": ",".join(str(t.get("role", "")) for t in group.turns),
                    }
                )
                self._seeds.append(
                    MemorySeed(
                        key=key,
                        content="\n".join(self._turn_content(t) for t in group.turns),
                        scope=ctx.scope,
                        tags=[ctx.sid],
                        metadata=metadata,
                        occurred_at=(
                            ctx.base_dt + timedelta(seconds=group.start) if ctx.base_dt else None
                        ),
                        source_session_id=ctx.sid,
                        answer_session_ids=ctx.answer_sessions,
                        question_type=ctx.qtype,
                    )
                )
                if any(bool(t.get("has_answer")) for t in group.turns):
                    evidence_keys.add(key)
            return fallbacks

        for t_idx, turn in enumerate(turns):
            key = f"{ctx.qid}/{ctx.key_sid}#{t_idx}"
            session_keys[ctx.sid].append(key)
            self._seeds.append(
                MemorySeed(
                    key=key,
                    content=self._turn_content(turn),
                    scope=ctx.scope,
                    tags=[ctx.sid],
                    metadata=self._seed_metadata(ctx.sid, str(turn.get("role", "")), ctx.date_text),
                    occurred_at=(ctx.base_dt + timedelta(seconds=t_idx) if ctx.base_dt else None),
                    source_session_id=ctx.sid,
                    answer_session_ids=ctx.answer_sessions,
                    question_type=ctx.qtype,
                )
            )
            if turn.get("has_answer"):
                evidence_keys.add(key)
        return 0

    def _parse(
        self,
        path: str,
        samples: Sequence[int] | None,
        max_questions: int | None,
    ) -> None:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            raise ValueError("LongMemEval root must be a JSON array")
        indices = list(samples) if samples is not None else list(range(len(data)))
        if max_questions is not None:
            indices = indices[:max_questions]
        for idx in indices:
            if idx < 0 or idx >= len(data):
                raise IndexError(f"LongMemEval sample index out of range: {idx}")
            self._parse_sample(data[idx])

    def _parse_sample(self, sample: Any) -> None:
        if not isinstance(sample, dict):
            raise ValueError("LongMemEval sample must be a JSON object")
        qid = str(sample["question_id"])
        scope = DatasetScope(org=self._opts.scope_org, user=qid)
        sessions = sample.get("haystack_sessions", [])
        session_ids = sample.get("haystack_session_ids", [])
        dates = sample.get("haystack_dates", [])
        if not isinstance(sessions, list):
            raise ValueError(f"LongMemEval {qid}: haystack_sessions must be a list")
        if len(session_ids) != len(sessions) or len(dates) != len(sessions):
            raise ValueError(
                f"LongMemEval {qid}: sessions/session_ids/dates length mismatch "
                f"({len(sessions)}/{len(session_ids)}/{len(dates)})"
            )
        answer_session_ids = {str(sid) for sid in sample.get("answer_session_ids", [])}
        answer_sessions = tuple(sorted(answer_session_ids))
        qtype = str(sample.get("question_type", ""))
        session_id_counts = Counter(str(sid) for sid in session_ids)
        session_occurrences: dict[str, int] = {}
        selected_session_count = 0
        evidence_keys: set[str] = set()
        session_keys: dict[str, list[str]] = {}
        sentence_fallbacks = 0

        for s_idx, turns in enumerate(sessions):
            sid = str(session_ids[s_idx])
            session_occurrences[sid] = session_occurrences.get(sid, 0) + 1
            key_sid = f"{sid}@{session_occurrences[sid]}" if session_id_counts[sid] > 1 else sid
            if self._opts.oracle_sessions and sid not in answer_session_ids:
                continue
            selected_session_count += 1
            session_keys.setdefault(sid, [])
            date_text = str(dates[s_idx])
            ctx = _SessionCtx(
                qid=qid,
                scope=scope,
                sid=sid,
                key_sid=key_sid,
                date_text=date_text,
                base_dt=parse_longmemeval_datetime(date_text),
                answer_sessions=answer_sessions,
                qtype=qtype,
            )
            sentence_fallbacks += self._ingest_session(ctx, turns, session_keys, evidence_keys)

        if not evidence_keys:
            for sid in answer_session_ids:
                evidence_keys.update(session_keys.get(sid, []))

        is_abstention = qid.endswith("_abs")
        if is_abstention:
            evidence_keys.clear()
        evidence_source_keys = (
            {sid: set(session_keys[sid]) for sid in answer_session_ids if sid in session_keys}
            if not is_abstention
            else {}
        )
        self._queries.append(
            DatasetQueryCase(
                query_id=qid,
                text=str(sample["question"]),
                scope=scope,
                relevant_keys=evidence_keys,
                relevant_source_keys=evidence_source_keys,
                expected_answer=str(sample.get("answer", "")),
                top_k=self._opts.top_k,
                disclosure=DisclosureLevel.L2,
                metadata={
                    "query_id": qid,
                    "question_type": qtype,
                    "bucket": qtype,
                    "question_date": str(sample.get("question_date", "")),
                    "abstention": "true" if is_abstention else "false",
                    "context_mode": (
                        "oracle_sessions" if self._opts.oracle_sessions else "full_haystack"
                    ),
                    "input_session_count": str(selected_session_count),
                    "haystack_session_count": str(len(sessions)),
                    "answer_cutoff": str(self._opts.answer_cutoff),
                    "answer_session_ids": ",".join(sorted(answer_session_ids)),
                    "answer_cutoffs": ",".join(str(c) for c in self._opts.answer_cutoffs),
                    "dialogue_turn_max_chars": str(self._opts.dialogue_turn_max_chars),
                    "sentence_fallback_request_count": str(sentence_fallbacks),
                },
            )
        )

    def _require_loaded(self) -> None:
        if not self._seeds and not self._queries:
            raise FileNotFoundError(
                f"LongMemEval dataset missing at {self._path}. "
                "Download longmemeval_s_cleaned.json from https://github.com/xiaowu0162/LongMemEval."
            )

    def seeds(self) -> Sequence[MemorySeed]:
        self._require_loaded()
        return self._seeds

    def queries(self) -> Sequence[DatasetQueryCase]:
        self._require_loaded()
        return self._queries


__all__ = ["LongMemEvalDataset", "LongMemEvalOptions", "parse_longmemeval_datetime"]
