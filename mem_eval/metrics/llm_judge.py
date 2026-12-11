"""Pluggable two-step LLM judge (answer synthesis + correctness grading)."""

from __future__ import annotations

import contextvars
import json
import os
import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any

from mem_eval.common.errors import MemEvalError
from mem_eval.common.hashing import sha256_bytes
from mem_eval.common.timefmt import now_iso
from mem_eval.metrics.mem0_longmemeval_prompt import (
    get_answer_generation_prompt as get_longmemeval_answer_prompt,
)
from mem_eval.metrics.mem0_longmemeval_prompt import (
    get_judge_prompt as get_longmemeval_judge_prompt,
)

ChatFn = Callable[[str, str], str]

GENERIC_PROMPT_PROFILE = "generic"
LONGMEMEVAL_PROMPT_PROFILE = "mem0_longmemeval"
_PROMPT_PROFILES = frozenset({GENERIC_PROMPT_PROFILE, LONGMEMEVAL_PROMPT_PROFILE})

_ANSWER_SYS = (
    "You answer questions strictly from the provided memories. "
    "If the memories do not contain the answer, reply exactly: I don't know."
)
_JUDGE_SYS = (
    "You are a strict grader for a long-term-memory QA benchmark. "
    "Decide whether the model answer matches the gold answer in meaning."
)
_ABSTENTION_RULE = (
    "If the gold answer indicates the information is unavailable/unanswerable, the response is "
    "correct only if it also clearly declines/abstains. If the gold answer is a concrete fact, "
    "an abstention is wrong."
)


class JudgeFailureClass(str, Enum):
    """Structured classification for judge protocol/parse failures."""

    PARSE_FAILURE = "parse_failure"


class JudgeParseError(MemEvalError):
    """Fail-closed error raised when a judge verdict cannot be parsed."""

    retryable = False

    def __init__(self, failure_class: JudgeFailureClass, message: str) -> None:
        super().__init__(message)
        self.failure_class = failure_class


@dataclass(frozen=True)
class JudgeCallContext:
    """Scoped attribution context bound around answer/judge model calls."""

    query_id: str = ""
    question_type: str = ""
    answer_session_ids: tuple[str, ...] = ()
    context_session_ids: tuple[str, ...] = ()
    correlation_id: str = ""

    @property
    def session_attribution(self) -> str:
        return "context_candidates" if self.context_session_ids else "sample_only"

    @property
    def context_contains_answer_session(self) -> bool:
        return bool(set(self.context_session_ids).intersection(self.answer_session_ids))

    def with_correlation_id(self) -> JudgeCallContext:
        if self.correlation_id:
            return self
        return replace(self, correlation_id=uuid.uuid4().hex)

    @classmethod
    def from_metric_metadata(
        cls,
        metadata: Mapping[str, Any],
        *,
        context_session_ids: tuple[str, ...] = (),
    ) -> JudgeCallContext:
        raw_ans = str(metadata.get("answer_session_ids", "") or "")
        ans_ids = tuple(item.strip() for item in raw_ans.split(",") if item.strip())
        return cls(
            query_id=str(metadata.get("query_id", "") or ""),
            question_type=str(metadata.get("question_type", "") or ""),
            answer_session_ids=ans_ids,
            context_session_ids=context_session_ids,
            correlation_id=str(metadata.get("correlation_id", "") or ""),
        )


_ACTIVE_JUDGE_CONTEXT: contextvars.ContextVar[JudgeCallContext | None] = contextvars.ContextVar(
    "mem_eval_active_judge_context",
    default=None,
)


def current_judge_call_context() -> JudgeCallContext:
    """Return the active JudgeCallContext for the current execution scope."""
    return _ACTIVE_JUDGE_CONTEXT.get() or JudgeCallContext()


@contextmanager
def judge_call_boundary(context: JudgeCallContext) -> Iterator[JudgeCallContext]:
    """Bind ``context`` for the duration of an answer/judge call."""
    token = _ACTIVE_JUDGE_CONTEXT.set(context)
    try:
        yield context
    finally:
        _ACTIVE_JUDGE_CONTEXT.reset(token)


def _sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def _record_protocol_failure(
    *,
    stage: str,
    context: JudgeCallContext,
    input_hash: str,
    output: str,
    reason: str,
) -> None:
    audit_path = os.environ.get("LME_CLIENT_API_AUDIT_PATH", "").strip()
    if not audit_path:
        return
    record = {
        "event": "protocol_failure",
        "timestamp": now_iso(utc=True),
        "stage": stage,
        "failure_class": JudgeFailureClass.PARSE_FAILURE.value,
        "reason": reason,
        "query_id": context.query_id,
        "correlation_id": context.correlation_id,
        "input_sha256": input_hash,
        "output_sha256": _sha256_text(output),
        "output_chars": len(output),
    }
    target = Path(audit_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _answer_user(question: str, memories: str, question_date: str) -> str:
    today = (
        f"Today's date is {question_date}. Compute relative time from it.\n"
        if question_date
        else ""
    )
    return (
        f"{today}"
        f"Memories:\n{memories}\n\n"
        f"Question: {question}\n"
        "Answer concisely using only the memories above. "
        "If the memories do not contain the answer, reply: I don't know."
    )


def _judge_user(question: str, gold: str, answer: str, strict: bool) -> str:
    leniency = (
        "Require the model answer to be essentially equivalent to the gold answer."
        if strict
        else "Be lenient about phrasing, formatting, and extra detail; "
        "judge correctness of the core fact."
    )
    return (
        f"Question: {question}\n"
        f"Gold answer: {gold}\n"
        f"Model answer: {answer}\n\n"
        f"{leniency}\n{_ABSTENTION_RULE}\n"
        'Respond with JSON only: {"label": "CORRECT" or "WRONG", "reasoning": "..."}'
    )


def _parse_correct(content: str) -> bool | None:
    text = (content or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1:
        try:
            label = str(json.loads(text[start : end + 1]).get("label", "")).strip().upper()
        except json.JSONDecodeError:
            label = ""
        if label == "CORRECT":
            return True
        if label == "WRONG":
            return False
    return None


def _parse_longmemeval_correct(content: str) -> bool | None:
    text = (content or "").strip().lower()
    marker = "</judge_thinking>"
    if marker in text:
        text = text.rsplit(marker, 1)[1].strip()
    verdict = text.strip("`*_ .!?\t\n\r")
    if verdict == "yes":
        return True
    if verdict == "no":
        return False
    yes_match = re.search(r"\byes\b", text)
    no_match = re.search(r"\bno\b", text)
    if yes_match and not no_match:
        return True
    if no_match and not yes_match:
        return False
    return None


def _session_ids_for_cutoff(metadata: Mapping[str, Any], cutoff: int) -> tuple[str, ...]:
    raw = metadata.get("context_session_ids", ())
    rows = raw[:cutoff] if isinstance(raw, (list, tuple)) else ()
    result: list[str] = []
    for row in rows:
        values = row if isinstance(row, (list, tuple)) else (row,)
        for value in values:
            session_id = str(value).strip()
            if session_id and session_id not in result:
                result.append(session_id)
    return tuple(result)


def _parsed_score(
    verdict: str,
    parsed: bool | None,
    *,
    prompt: str,
    context: JudgeCallContext,
) -> float:
    if parsed is None:
        _record_protocol_failure(
            stage="judge",
            context=context,
            input_hash=_sha256_text(prompt),
            output=verdict,
            reason="unparseable_judge_verdict",
        )
        raise JudgeParseError(
            JudgeFailureClass.PARSE_FAILURE,
            "judge verdict is not parseable "
            f"(output_chars={len(verdict)}, output_sha256={_sha256_text(verdict)})",
        )
    return 1.0 if parsed else 0.0


class LLMJudge:
    """Two-step LLM judge: synthesize answer from retrieved memories, then grade against gold."""

    def __init__(
        self,
        chat: ChatFn,
        strict: bool = False,
        prompt_profile: str = GENERIC_PROMPT_PROFILE,
        judge_chat: ChatFn | None = None,
    ) -> None:
        if prompt_profile not in _PROMPT_PROFILES:
            raise ValueError(f"unknown prompt profile: {prompt_profile}")
        self._answer_chat = chat
        self._judge_chat = judge_chat or chat
        self._strict = strict
        self._prompt_profile = prompt_profile
        self._records: list[dict[str, object]] = []

    @property
    def records(self) -> list[dict[str, object]]:
        return list(self._records)

    def __call__(
        self,
        query: str,
        expected: str,
        contexts: Sequence[str],
        meta: Mapping[str, Any] | None = None,
    ) -> float:
        metadata = meta or {}
        primary_cutoff = int(metadata.get("answer_cutoff", len(contexts)))
        return self.score_cutoffs(query, expected, contexts, metadata)[primary_cutoff]

    def score_cutoffs(
        self,
        query: str,
        expected: str,
        contexts: Sequence[str],
        meta: Mapping[str, Any] | None = None,
    ) -> dict[int, float]:
        """Generate and judge every requested cutoff while keeping one record per query."""
        metadata = meta or {}
        primary_cutoff = int(metadata.get("answer_cutoff", len(contexts)))
        raw_cutoffs = str(metadata.get("answer_cutoffs", primary_cutoff))
        cutoffs = list(
            dict.fromkeys(int(val.strip()) for val in raw_cutoffs.split(",") if val.strip())
        )
        if primary_cutoff not in cutoffs:
            cutoffs.insert(0, primary_cutoff)

        cutoff_records: dict[str, dict[str, object]] = {}
        scores: dict[int, float] = {}
        for cutoff in cutoffs:
            answer_rec = self.answer_cutoff(query, expected, contexts, metadata, cutoff=cutoff)
            score, full_rec = self.judge_answer(answer_rec, metadata)
            scores[cutoff] = score
            cutoff_records[str(cutoff)] = full_rec

        primary_record = dict(cutoff_records[str(primary_cutoff)])
        primary_record["cutoffs"] = cutoff_records
        self._records.append(primary_record)
        return scores

    def _build_answer_record(
        self,
        query: str,
        expected: str,
        contexts: Sequence[str],
        metadata: Mapping[str, Any],
    ) -> dict[str, object]:
        cutoff = int(metadata["_cutoff"])
        question_date = str(metadata.get("question_date", "") or "")
        answer_contexts = list(contexts[:cutoff])
        selected_session_ids = list(metadata.get("context_session_ids", ())[:cutoff])
        prompt_dates: list[str] = []
        prompt_msg_dates: list[str] = []
        prompt_evt_dates: list[str] = []
        prompt_ranks: list[int] = []

        if self._prompt_profile == LONGMEMEVAL_PROMPT_PROFILE:
            context_dates = metadata.get("context_dates", [])
            message_dates = metadata.get("context_message_dates", [])
            event_dates = metadata.get("context_event_dates", [])
            search_results = [
                {
                    "memory": content,
                    "created_at": context_dates[idx] if idx < len(context_dates) else "",
                    "message_at": message_dates[idx] if idx < len(message_dates) else "",
                    "event_at": event_dates[idx] if idx < len(event_dates) else "",
                    "retrieval_rank": idx + 1,
                }
                for idx, content in enumerate(answer_contexts)
            ]
            prompt_dates = [str(item["created_at"]) for item in search_results]
            prompt_msg_dates = [str(item["message_at"]) for item in search_results]
            prompt_evt_dates = [str(item["event_at"]) for item in search_results]
            prompt_ranks = [int(item["retrieval_rank"]) for item in search_results]
            answer_prompt = get_longmemeval_answer_prompt(
                question=query, search_results=search_results, question_date=question_date
            )
            answer = self._answer_chat("", answer_prompt).strip()
        else:
            memories = (
                "\n".join(f"- {content}" for content in answer_contexts)
                or "(no memories retrieved)"
            )
            answer = self._answer_chat(
                _ANSWER_SYS, _answer_user(query, memories, question_date)
            ).strip()

        return {
            "question": query,
            "query_id": metadata.get("query_id", ""),
            "gold_answer": expected,
            "model_answer": answer,
            "prompt_profile": self._prompt_profile,
            "retrieved_context_count": len(contexts),
            "answer_cutoff": cutoff,
            "context_count": len(answer_contexts),
            "context_chars": sum(len(content) for content in answer_contexts),
            "context_previews": [content[:2000] for content in answer_contexts],
            "context_contents": list(answer_contexts),
            "context_dates": prompt_dates,
            "context_message_dates": prompt_msg_dates,
            "context_event_dates": prompt_evt_dates,
            "context_session_ids": selected_session_ids,
            "context_retrieval_ranks": prompt_ranks,
            "context_order": "rrf_retrieval_order_after_cutoff",
        }

    def answer_cutoff(
        self,
        query: str,
        expected: str,
        contexts: Sequence[str],
        metadata: Mapping[str, Any],
        cutoff: int | None = None,
    ) -> dict[str, object]:
        """Execute only the answer model call for one cutoff stage."""
        effective_cutoff = (
            cutoff if cutoff is not None else int(metadata.get("answer_cutoff", len(contexts)))
        )
        context = JudgeCallContext.from_metric_metadata(
            metadata,
            context_session_ids=_session_ids_for_cutoff(metadata, effective_cutoff),
        ).with_correlation_id()
        enriched = {**metadata, "_cutoff": effective_cutoff}
        with judge_call_boundary(context):
            return self._build_answer_record(query, expected, contexts, enriched)

    def judge_answer(
        self,
        answer_record: Mapping[str, Any],
        metadata: Mapping[str, Any],
    ) -> tuple[float, dict[str, object]]:
        """Execute only the judge model call for one cutoff stage."""
        cutoff = int(answer_record.get("answer_cutoff", 0))
        judge_metadata = {
            **metadata,
            "context_session_ids": answer_record.get(
                "context_session_ids", metadata.get("context_session_ids", ())
            ),
        }
        context = JudgeCallContext.from_metric_metadata(
            judge_metadata,
            context_session_ids=_session_ids_for_cutoff(judge_metadata, cutoff),
        ).with_correlation_id()
        with judge_call_boundary(context):
            question = str(answer_record["question"])
            expected = str(answer_record["gold_answer"])
            answer = str(answer_record["model_answer"])
            question_date = str(metadata.get("question_date", "") or "")
            if self._prompt_profile == LONGMEMEVAL_PROMPT_PROFILE:
                judge_prompt = get_longmemeval_judge_prompt(
                    question=question,
                    answer=expected,
                    response=answer,
                    question_date=question_date,
                )
                verdict = self._judge_chat("", judge_prompt)
                parsed = _parse_longmemeval_correct(verdict)
            else:
                judge_prompt = _judge_user(question, expected, answer, self._strict)
                verdict = self._judge_chat(_JUDGE_SYS, judge_prompt)
                parsed = _parse_correct(verdict)
            score = _parsed_score(verdict, parsed, prompt=judge_prompt, context=context)
            record = dict(answer_record)
            record.update({"judge_output": verdict, "judge_parsed": parsed, "score": score})
            return score, record


__all__ = [
    "GENERIC_PROMPT_PROFILE",
    "LONGMEMEVAL_PROMPT_PROFILE",
    "ChatFn",
    "JudgeCallContext",
    "JudgeFailureClass",
    "JudgeParseError",
    "LLMJudge",
    "current_judge_call_context",
    "judge_call_boundary",
]
