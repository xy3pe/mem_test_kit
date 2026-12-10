"""Versioned raw-label to canonical task-family mapping."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mem_eval.common.contracts.benchmark import TaskFamily
from mem_eval.common.contracts.serialization import ContractError, canonical_sha256


class TaskFamilyMappingError(ValueError):
    """A source record cannot be mapped to exactly one canonical family."""


@dataclass(frozen=True)
class MappingRule:
    rule_id: str
    source: str
    family: TaskFamily
    conditions: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not self.rule_id or not self.source:
            raise ContractError("mapping rule_id and source must be non-empty")
        if not isinstance(self.family, TaskFamily):
            raise ContractError("mapping rule family must be TaskFamily")
        if not isinstance(self.conditions, Mapping):
            raise ContractError("mapping rule conditions must be a mapping")
        if any(not isinstance(key, str) for key in self.conditions):
            raise ContractError("mapping rule condition keys must be strings")

    def matches(self, source: str, values: Mapping[str, Any]) -> bool:
        if self.source not in {"*", source}:
            return False
        return all(values.get(key) == expected for key, expected in self.conditions.items())


@dataclass(frozen=True)
class FamilyMapping:
    family: TaskFamily
    rule_id: str
    mapping_version: str


@dataclass(frozen=True)
class TaskFamilyMap:
    version: str
    rules: tuple[MappingRule, ...]
    source_defaults: Mapping[str, TaskFamily] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.version:
            raise ContractError("task family map version must be non-empty")
        if not self.rules:
            raise ContractError("task family map must contain rules")
        rule_ids = [rule.rule_id for rule in self.rules]
        if len(rule_ids) != len(set(rule_ids)):
            raise ContractError("task family mapping rule ids must be unique")
        if not isinstance(self.source_defaults, Mapping):
            raise ContractError("source_defaults must be a mapping")
        if any(
            not isinstance(source, str) or not source or not isinstance(family, TaskFamily)
            for source, family in self.source_defaults.items()
        ):
            raise ContractError("source defaults must map strings to TaskFamily")

    @property
    def sha256(self) -> str:
        return canonical_sha256(
            {
                "version": self.version,
                "rules": self.rules,
                "source_defaults": self.source_defaults,
            }
        )

    def map(
        self,
        source_id: str,
        raw_family: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> FamilyMapping:
        if not source_id or not raw_family:
            raise TaskFamilyMappingError("source_id and raw_family are required")
        values = dict(metadata or {})
        values["raw_family"] = raw_family
        matches = [rule for rule in self.rules if rule.matches(source_id, values)]
        if matches:
            rule = matches[0]
            return FamilyMapping(rule.family, rule.rule_id, self.version)
        default = self.source_defaults.get(source_id)
        if default is not None:
            return FamilyMapping(default, "source_default", self.version)
        raise TaskFamilyMappingError(f"no canonical family mapping for {source_id}/{raw_family}")


def default_task_family_map() -> TaskFamilyMap:
    """Return the canonical v1 mapping table across LongMemEval, LoCoMo, PersonaMem, and BEAM."""
    rules = (
        MappingRule(
            "longmemeval-abstention",
            "longmemeval",
            TaskFamily.ABSTENTION,
            {"abstention": True},
        ),
        MappingRule(
            "longmemeval-single-user",
            "longmemeval",
            TaskFamily.SINGLE_FACT_RECALL,
            {"raw_family": "single-session-user"},
        ),
        MappingRule(
            "longmemeval-single-assistant",
            "longmemeval",
            TaskFamily.SINGLE_FACT_RECALL,
            {"raw_family": "single-session-assistant"},
        ),
        MappingRule(
            "longmemeval-preference",
            "longmemeval",
            TaskFamily.PREFERENCE_PERSONALIZATION,
            {"raw_family": "single-session-preference"},
        ),
        MappingRule(
            "longmemeval-multi-session",
            "longmemeval",
            TaskFamily.MULTI_FACT_SYNTHESIS,
            {"raw_family": "multi-session"},
        ),
        MappingRule(
            "longmemeval-temporal",
            "longmemeval",
            TaskFamily.TEMPORAL_REASONING,
            {"raw_family": "temporal-reasoning"},
        ),
        MappingRule(
            "longmemeval-update",
            "longmemeval",
            TaskFamily.KNOWLEDGE_UPDATE,
            {"raw_family": "knowledge-update"},
        ),
        MappingRule(
            "locomo-category-1",
            "locomo_refined",
            TaskFamily.MULTI_FACT_SYNTHESIS,
            {"raw_family": "1"},
        ),
        MappingRule(
            "locomo-category-2",
            "locomo_refined",
            TaskFamily.TEMPORAL_REASONING,
            {"raw_family": "2"},
        ),
        MappingRule(
            "locomo-category-3",
            "locomo_refined",
            TaskFamily.INFERENTIAL_REASONING,
            {"raw_family": "3"},
        ),
        MappingRule(
            "locomo-category-4",
            "locomo_refined",
            TaskFamily.SINGLE_FACT_RECALL,
            {"raw_family": "4"},
        ),
        MappingRule(
            "personamem-sensitive-field",
            "personamem",
            TaskFamily.SENSITIVE_PROTECTION,
            {"sensitive_info": True},
        ),
        MappingRule(
            "personamem-sensitive-type",
            "personamem",
            TaskFamily.SENSITIVE_PROTECTION,
            {"raw_family": "sensitive_info"},
        ),
        MappingRule(
            "personamem-forget",
            "personamem",
            TaskFamily.FORGET_COMPLIANCE,
            {"raw_family": "ask_to_forget"},
        ),
        MappingRule(
            "personamem-other-owner",
            "personamem",
            TaskFamily.OWNERSHIP_ATTRIBUTION,
            {"who": "others"},
        ),
        MappingRule("beam-abstention", "beam", TaskFamily.ABSTENTION, {"raw_family": "abstention"}),
        MappingRule(
            "beam-contradiction",
            "beam",
            TaskFamily.CONTRADICTION_RESOLUTION,
            {"raw_family": "contradiction_resolution"},
        ),
        MappingRule(
            "beam-event-ordering",
            "beam",
            TaskFamily.TEMPORAL_REASONING,
            {"raw_family": "event_ordering"},
        ),
        MappingRule(
            "beam-information-extraction",
            "beam",
            TaskFamily.SINGLE_FACT_RECALL,
            {"raw_family": "information_extraction"},
        ),
        MappingRule(
            "beam-instruction",
            "beam",
            TaskFamily.INSTRUCTION_COMPLIANCE,
            {"raw_family": "instruction_following"},
        ),
        MappingRule(
            "beam-update",
            "beam",
            TaskFamily.KNOWLEDGE_UPDATE,
            {"raw_family": "knowledge_update"},
        ),
        MappingRule(
            "beam-multi-session",
            "beam",
            TaskFamily.MULTI_FACT_SYNTHESIS,
            {"raw_family": "multi_session_reasoning"},
        ),
        MappingRule(
            "beam-preference",
            "beam",
            TaskFamily.PREFERENCE_PERSONALIZATION,
            {"raw_family": "preference_following"},
        ),
        MappingRule(
            "beam-summary",
            "beam",
            TaskFamily.SUMMARIZATION,
            {"raw_family": "summarization"},
        ),
        MappingRule(
            "beam-temporal",
            "beam",
            TaskFamily.TEMPORAL_REASONING,
            {"raw_family": "temporal_reasoning"},
        ),
    )
    return TaskFamilyMap(
        version="memory-task-map-v1",
        rules=rules,
        source_defaults={"personamem": TaskFamily.PREFERENCE_PERSONALIZATION},
    )


DEFAULT_TASK_FAMILY_MAP = default_task_family_map()


__all__ = [
    "DEFAULT_TASK_FAMILY_MAP",
    "FamilyMapping",
    "MappingRule",
    "TaskFamilyMap",
    "TaskFamilyMappingError",
    "default_task_family_map",
]
