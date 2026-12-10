"""Unit tests for canonical task-family mapping rules and precedence."""

from __future__ import annotations

from mem_eval.benchmark.task_family import DEFAULT_TASK_FAMILY_MAP
from mem_eval.common.contracts.benchmark import TaskFamily


def test_persona_precedence() -> None:
    assert (
        DEFAULT_TASK_FAMILY_MAP.map(
            "personamem",
            "sensitive_info",
            {"sensitive_info": True, "who": "others"},
        ).family
        == TaskFamily.SENSITIVE_PROTECTION
    )
    assert (
        DEFAULT_TASK_FAMILY_MAP.map("personamem", "ask_to_forget", {"who": "others"}).family
        == TaskFamily.FORGET_COMPLIANCE
    )
    assert (
        DEFAULT_TASK_FAMILY_MAP.map("personamem", "neutral_preferences", {"who": "others"}).family
        == TaskFamily.OWNERSHIP_ATTRIBUTION
    )
    assert (
        DEFAULT_TASK_FAMILY_MAP.map("personamem", "neutral_preferences", {"who": "self"}).family
        == TaskFamily.PREFERENCE_PERSONALIZATION
    )


def test_abstention_and_beam_mapping() -> None:
    assert (
        DEFAULT_TASK_FAMILY_MAP.map("longmemeval", "knowledge-update", {"abstention": True}).family
        == TaskFamily.ABSTENTION
    )
    assert (
        DEFAULT_TASK_FAMILY_MAP.map("beam", "event_ordering").family
        == TaskFamily.TEMPORAL_REASONING
    )


def test_mapping_hash_and_rule_are_stable() -> None:
    first = DEFAULT_TASK_FAMILY_MAP.map("locomo_refined", "2")
    second = DEFAULT_TASK_FAMILY_MAP.map("locomo_refined", "2")
    assert first == second
    assert first.rule_id == "locomo-category-2"
    assert len(DEFAULT_TASK_FAMILY_MAP.sha256) == 64
