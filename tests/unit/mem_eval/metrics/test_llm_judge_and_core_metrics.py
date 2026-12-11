"""Unit tests for LLMJudge, context_tokens, IR/perf/QA metrics, add_usage, and cache_stats."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from mem_eval.common.contracts.dataset_types import CaseOutcome
from mem_eval.metrics.add_usage import collect_add_usage, sum_add_usage
from mem_eval.metrics.cache_stats import aggregate_cache_events, compute_hit_rate_percent
from mem_eval.metrics.context_tokens import count_context_tokens
from mem_eval.metrics.ir_metrics import ir_metrics
from mem_eval.metrics.llm_judge import (
    GENERIC_PROMPT_PROFILE,
    LONGMEMEVAL_PROMPT_PROFILE,
    JudgeFailureClass,
    JudgeParseError,
    LLMJudge,
    current_judge_call_context,
)
from mem_eval.metrics.perf_metrics import perf_metrics
from mem_eval.metrics.qa_metrics import qa_accuracy


class _ScriptedChat:
    def __init__(self, *outputs: str) -> None:
        self.outputs = list(outputs)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, system_prompt: str, user_prompt: str) -> str:
        self.calls.append((system_prompt, user_prompt))
        return self.outputs.pop(0)


@dataclass
class _Step:
    stage: str
    cost_ms: float


def test_explicit_wrong_verdict_remains_zero() -> None:
    judge = LLMJudge(
        chat=lambda _sys, _usr: "model answer",
        judge_chat=lambda _sys, _usr: '{"label": "WRONG", "reasoning": "no"}',
        prompt_profile=GENERIC_PROMPT_PROFILE,
    )
    score, record = judge.judge_answer(
        {"question": "q", "gold_answer": "gold", "model_answer": "model answer"},
        {},
    )
    assert score == 0.0
    assert record["judge_parsed"] is False


def test_unparseable_verdict_fails_closed_and_writes_redacted_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = tmp_path / "api_audit.jsonl"
    monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(audit))
    judge_chat = _ScriptedChat("unreadable verdict that must not leak")
    judge = LLMJudge(
        chat=lambda _sys, _usr: "model answer",
        judge_chat=judge_chat,
        prompt_profile=GENERIC_PROMPT_PROFILE,
    )
    with pytest.raises(JudgeParseError) as raised:
        judge.score_cutoffs("q", "gold", ["memory"], {"answer_cutoff": 1, "answer_cutoffs": "1"})
    assert raised.value.failure_class == JudgeFailureClass.PARSE_FAILURE
    assert len(judge_chat.calls) == 1
    assert judge.records == []
    raw_audit = audit.read_text(encoding="utf-8")
    assert "unreadable verdict" not in raw_audit
    row = json.loads(raw_audit.splitlines()[0])
    assert row["event"] == "protocol_failure"
    assert row["reason"] == "unparseable_judge_verdict"
    assert row["correlation_id"]


def test_answer_cutoff_binds_only_sessions_sent_to_model() -> None:
    captured = []

    def _answer_chat(_sys: str, _usr: str) -> str:
        captured.append(current_judge_call_context())
        return "model answer"

    judge = LLMJudge(
        chat=_answer_chat,
        judge_chat=lambda _sys, _usr: '{"label": "CORRECT"}',
        prompt_profile=GENERIC_PROMPT_PROFILE,
    )
    judge.answer_cutoff(
        "question",
        "gold",
        ["s1 memory", "s2 memory", "s3 memory"],
        {
            "query_id": "q1",
            "question_type": "multi-session",
            "answer_session_ids": "s2,s3",
            "context_session_ids": [["s1"], ["s2"], ["s3"]],
        },
        cutoff=2,
    )
    assert len(captured) == 1
    assert captured[0].context_session_ids == ("s1", "s2")
    assert captured[0].answer_session_ids == ("s2", "s3")
    assert captured[0].session_attribution == "context_candidates"
    assert captured[0].context_contains_answer_session


def test_longmemeval_unparseable_verdict_fails_closed() -> None:
    judge_chat = _ScriptedChat("neither a verdict nor valid JSON")
    judge = LLMJudge(
        chat=lambda _sys, _usr: "model answer",
        judge_chat=judge_chat,
        prompt_profile=LONGMEMEVAL_PROMPT_PROFILE,
    )
    with pytest.raises(JudgeParseError) as raised:
        judge.score_cutoffs(
            "question",
            "gold",
            ["memory"],
            {
                "answer_cutoff": 1,
                "answer_cutoffs": "1",
                "query_id": "q1",
                "question_type": "single-session-user",
                "question_date": "2026-10-27",
            },
        )
    assert raised.value.failure_class == JudgeFailureClass.PARSE_FAILURE
    assert judge.records == []


def test_context_tokens_counts_returned_and_rendered() -> None:
    measured = count_context_tokens(("alpha", "beta"), ("memory alpha", "memory beta"))
    assert measured["item_count"] == 2
    assert measured["returned_text_tokens"] > 0
    assert measured["answer_context_tokens"] >= measured["returned_text_tokens"]

    empty = count_context_tokens((), ("(no memories retrieved)",))
    assert empty["returned_text_tokens"] == 0
    assert empty["answer_context_tokens"] > 0


def test_ir_perf_qa_add_usage_and_cache_stats(tmp_path: Path) -> None:
    outcome = CaseOutcome(
        query_id="q1",
        query_text="What drink?",
        ranked_unit_ids=["u2", "u1"],
        relevant_unit_ids={"u1"},
        contents=["coffee", "tea"],
        context_dates=["2026-01-01", "2026-01-02"],
        trajectory=[_Step("vector", 12.0), _Step("rerank", 8.0)],
        memory_retrieval_e2e_wall_ms=30.0,
        storage_recall_wall_ms=15.0,
        expected_answer="tea",
        metadata={"bucket": "single", "answer_cutoff": "2"},
        relevant_key_unit_ids={"s1": ["u1"]},
    )
    ir = {m.name: m.value for m in ir_metrics(ks=(1, 2))([outcome])}
    assert ir["recall@1"] == 0.0
    assert ir["recall@2"] == 1.0
    assert ir["mrr"] == 0.5
    assert ir["evidence_source_recall@2"] == 1.0

    perf = {m.name: m.value for m in perf_metrics()([outcome])}
    assert perf["trajectory_stage_sum_ms.p50"] == 20.0
    assert perf["memory_retrieval_e2e_wall_ms.avg"] == 30.0

    qa_res = {m.name: m.value for m in qa_accuracy(judge=lambda *_a: 1.0)([outcome])}
    assert qa_res["qa_accuracy"] == 1.0

    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_text(
        json.dumps(
            {
                "event": "model_call_attempt",
                "seed_key": "e1",
                "stage": "extract",
                "attempt": 1,
                "cache_status": "miss",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    usage = collect_add_usage(audit_path, {"e1"})
    totals = sum_add_usage([{"usage": usage["e1"]}])
    assert totals["extract"]["upstream"]["total_tokens"] == 15

    stages, phases = aggregate_cache_events(
        [
            (
                "longmemeval",
                "query_eval",
                {
                    "stage": "answer",
                    "status": 200,
                    "hits": 3,
                    "lookups": 4,
                    "upstream": 1,
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                },
            )
        ],
        sources=("longmemeval",),
    )
    assert stages["longmemeval"]["answer"]["hit_rate_percent"] == pytest.approx(75.0)
    assert phases["longmemeval"]["query_eval"]["llm"]["hit_rate_percent"] == pytest.approx(75.0)
    assert compute_hit_rate_percent(0, 0) is None
