"""Unit tests for canonical serialization, benchmark, event, SUT, and task-protocol contracts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

import pytest

from mem_eval.common.contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from mem_eval.common.contracts.events import (
    Event,
    EventActor,
    EventContext,
    EventContractError,
    serialize_event,
)
from mem_eval.common.contracts.specs import (
    ArtifactRef,
    ContractError,
    TokenLimit,
    canonical_json_bytes,
    canonical_sha256,
)
from mem_eval.common.contracts.sut import SearchRequest
from mem_eval.common.contracts.task_protocol import (
    AnswerInput,
    JudgeResult,
    ModelPrompt,
    PromptMessage,
)

_HASH = "b" * 64
_PROFILE = ContextProfile("full", "full", None)


class _ExampleEnum(str, Enum):
    VALUE = "value"


@dataclass(frozen=True)
class _ExampleContract:
    value: str
    choices: frozenset[str]
    enum_value: _ExampleEnum


def _make_history(history_id: str = "h1", event_id: str = "e1") -> HistoryCase:
    return HistoryCase(
        history_id=history_id,
        dataset_id="fixture",
        source_version="v1",
        context_profile_id="full",
        scope_org="fixture",
        scope_user=history_id,
        events=(
            HistoryEvent(
                event_id=event_id,
                turn_id=event_id,
                session_id="s1",
                role="user",
                content="hello",
            ),
        ),
    )


def _make_query(
    query_id: str = "q1",
    history_id: str = "h1",
    question: str = "hello?",
) -> QueryCase:
    return QueryCase(
        query_id=query_id,
        history_id=history_id,
        question=question,
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="4",
    )


def _make_event(payload: dict[str, object]) -> Event:
    return Event(
        schema_version=1,
        event_id="event-1",
        event_type="stage.completed",
        actor=EventActor.BUSINESS,
        occurred_at="2026-10-23T00:00:00+00:00",
        context=EventContext(
            run_id="run-1",
            sample_id=0,
            stage_execution_id="exec-1",
            stage_name="extract",
        ),
        payload=payload,
    )


def test_mapping_dataclass_set_and_enum_are_stable() -> None:
    first = _ExampleContract("x", frozenset({"b", "a"}), _ExampleEnum.VALUE)
    second = {"choices": {"a", "b"}, "enum_value": "value", "value": "x"}
    first_bytes = canonical_json_bytes(first)
    assert first_bytes == canonical_json_bytes(second)
    assert first_bytes == b'{"choices":["a","b"],"enum_value":"value","value":"x"}'
    assert canonical_sha256(first) == canonical_sha256(second)


def test_non_finite_float_is_rejected() -> None:
    with pytest.raises(ContractError):
        canonical_json_bytes({"score": math.nan})


def test_disabled_token_limit_uses_upstream_default() -> None:
    assert TokenLimit(False).effective == "upstream_default"
    assert TokenLimit(True, 4096).effective == 4096
    with pytest.raises(ContractError):
        TokenLimit(False, 4096)
    with pytest.raises(ContractError):
        TokenLimit(True, 0)


def test_bundle_rejects_duplicate_ids_and_missing_history() -> None:
    with pytest.raises(ContractError):
        BenchmarkBundle(
            "fixture",
            "v1",
            "map-v1",
            _PROFILE,
            (_make_history(),),
            (_make_query("q1"), _make_query("q1")),
        )
    with pytest.raises(ContractError):
        BenchmarkBundle(
            "fixture",
            "v1",
            "map-v1",
            _PROFILE,
            (_make_history(),),
            (_make_query(history_id="missing"),),
        )


def test_same_question_text_with_different_query_ids_is_allowed() -> None:
    bundle = BenchmarkBundle(
        "fixture",
        "v1",
        "map-v1",
        _PROFILE,
        (_make_history(),),
        (_make_query("q1", question="same"), _make_query("q2", question="same")),
    )
    assert len(bundle.queries) == 2


def test_context_profile_normalization_and_validation() -> None:
    profile = ContextProfile("32k", "chat_history_32k_link", 32768, "32K")
    assert profile.profile_id == "32k"
    assert canonical_sha256(profile) == canonical_sha256(profile)
    with pytest.raises(ContractError):
        ContextProfile("32K", "history", 32768)
    with pytest.raises(ContractError):
        ContextProfile("full", "history", 0)


def test_event_is_canonical_and_rejects_secrets() -> None:
    artifact = ArtifactRef("stage/result.json", _HASH, 12, "application/json")
    first = serialize_event(_make_event({"artifacts": [artifact], "ok": True}))
    second = serialize_event(_make_event({"ok": True, "artifacts": [artifact]}))
    assert first == second
    assert b'"sha256":"' + _HASH.encode("ascii") + b'"' in first

    with pytest.raises(EventContractError):
        _make_event({"request": {"api_key": "not-stored"}})
    with pytest.raises(EventContractError):
        _make_event({"headers": [{"Authorization": "Bearer secret"}]})


def test_search_requires_frozen_top_n_range_without_clamping() -> None:
    with pytest.raises(ContractError):
        SearchRequest(
            store_id="a" * 64,
            query_id="q",
            retrieval_execution_id="r",
            question="question",
            top_n=201,
        )
    request = SearchRequest(
        store_id="a" * 64,
        query_id="q",
        retrieval_execution_id="r",
        question="question",
        top_n=200,
    )
    assert request.top_n == 200


def test_task_protocol_answer_input_and_judge_score() -> None:
    answer = AnswerInput(
        query_id="q1",
        question="What?",
        task_family=TaskFamily.SINGLE_FACT_RECALL,
        response_contract=ResponseContract.OPEN_ENDED,
        contexts=("memory",),
        rendered_context_fragments=("memory",),
        prompt=ModelPrompt((PromptMessage("user", "question"),)),
    )
    assert not hasattr(answer, "gold")
    assert not hasattr(answer, "expected_answer")
    with pytest.raises(ContractError):
        JudgeResult(score=1.2, passed=True)
