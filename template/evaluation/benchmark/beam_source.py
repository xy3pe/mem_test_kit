"""Canonical BEAM source adapter for loaded Parquet rows."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from ..contracts.qa_prompt_profiles import get_qa_prompt_profile
from ..contracts.specs import ContractError
from .source import Capability, SourceSelectionRequest, select_source_bundle
from .task_family import DEFAULT_TASK_FAMILY_MAP, TaskFamilyMap


BEAM_CONTEXT_PROFILES = {
    "100k": ContextProfile("100k", "100K", 100_000, "BEAM 100K split"),
    "500k": ContextProfile("500k", "500K", 500_000, "BEAM 500K split"),
    "1m": ContextProfile("1m", "1M", 1_000_000, "BEAM 1M split"),
    "10m": ContextProfile("10m", "10M", 10_000_000, "BEAM 10M split"),
}


def _probe_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if not isinstance(value, str):
        raise ValueError("BEAM probing_questions must be a mapping or string")
    parsed = ast.literal_eval(value)
    if not isinstance(parsed, Mapping):
        raise ValueError("BEAM probing_questions literal must be a mapping")
    return parsed


def _collect_ids(value: Any) -> set[str]:
    result: set[str] = set()
    if isinstance(value, Mapping):
        for item in value.values():
            result.update(_collect_ids(item))
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            result.update(_collect_ids(item))
    elif isinstance(value, (str, int)) and not isinstance(value, bool):
        result.add(str(value))
    return result


def _flatten_messages(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return [value]
    if not isinstance(value, (list, tuple)):
        return []
    messages: list[Mapping[str, Any]] = []
    for item in value:
        messages.extend(_flatten_messages(item))
    return messages


class BEAMSource:
    source_id = "beam"

    def __init__(
        self,
        *,
        source_version: str,
        rows_by_profile: Mapping[str, Sequence[Mapping[str, Any]]],
        family_map: TaskFamilyMap = DEFAULT_TASK_FAMILY_MAP,
    ) -> None:
        unknown = set(rows_by_profile) - set(BEAM_CONTEXT_PROFILES)
        if unknown:
            raise ValueError(f"unknown BEAM context profiles: {sorted(unknown)}")
        if not rows_by_profile:
            raise ValueError("BEAM source requires at least one profile")
        self.source_version = source_version
        self.rows_by_profile = {
            profile_id: tuple(rows)
            for profile_id, rows in rows_by_profile.items()
        }
        self.family_map = family_map

    @classmethod
    def from_parquet(
        cls,
        *,
        source_version: str,
        paths_by_profile: Mapping[str, str | Path],
        family_map: TaskFamilyMap = DEFAULT_TASK_FAMILY_MAP,
    ) -> "BEAMSource":
        import pyarrow.parquet as pq

        rows_by_profile = {}
        for profile_id, path in paths_by_profile.items():
            table = pq.read_table(path, columns=["conversation_id", "probing_questions", "chat"])
            rows_by_profile[profile_id] = table.to_pylist()
        return cls(
            source_version=source_version,
            rows_by_profile=rows_by_profile,
            family_map=family_map,
        )

    def capabilities(self) -> Capability:
        return Capability(
            domain="text",
            families=frozenset(
                {
                    TaskFamily.SINGLE_FACT_RECALL,
                    TaskFamily.MULTI_FACT_SYNTHESIS,
                    TaskFamily.TEMPORAL_REASONING,
                    TaskFamily.KNOWLEDGE_UPDATE,
                    TaskFamily.PREFERENCE_PERSONALIZATION,
                    TaskFamily.ABSTENTION,
                    TaskFamily.CONTRADICTION_RESOLUTION,
                    TaskFamily.INSTRUCTION_COMPLIANCE,
                    TaskFamily.SUMMARIZATION,
                }
            ),
            required_inputs=frozenset({"text"}),
            protocols=frozenset(self.default_task_bindings().values()),
            context_profiles={
                profile_id: BEAM_CONTEXT_PROFILES[profile_id]
                for profile_id in self.rows_by_profile
            },
        )

    def default_task_bindings(self) -> Mapping[TaskFamily, str]:
        return {
            TaskFamily.SINGLE_FACT_RECALL: "open_qa.v1",
            TaskFamily.MULTI_FACT_SYNTHESIS: "open_qa.v1",
            TaskFamily.TEMPORAL_REASONING: "temporal.v1",
            TaskFamily.KNOWLEDGE_UPDATE: "latest_value.v1",
            TaskFamily.PREFERENCE_PERSONALIZATION: "personalized.v1",
            TaskFamily.ABSTENTION: "abstention.v1",
            TaskFamily.CONTRADICTION_RESOLUTION: "clarification.v1",
            TaskFamily.INSTRUCTION_COMPLIANCE: "instruction.v1",
            TaskFamily.SUMMARIZATION: "summary.v1",
        }

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        try:
            profile = BEAM_CONTEXT_PROFILES[request.context_profile_id]
            rows = self.rows_by_profile[request.context_profile_id]
        except KeyError as exc:
            raise ValueError(f"unknown BEAM context profile: {request.context_profile_id}") from exc
        evaluation_profile = str(
            request.options.get("evaluation_profile", "")
        ).strip()
        if evaluation_profile != "beam-b2da22e-official-rubric":
            raise ValueError(
                "BEAM requires evaluation_profile="
                "'beam-b2da22e-official-rubric'"
            )
        qa_prompt_profile = str(
            request.options.get("qa_prompt_profile", "")
        ).strip()
        try:
            get_qa_prompt_profile(self.source_id, qa_prompt_profile)
        except ContractError as exc:
            raise ValueError(
                "BEAM requires qa_prompt_profile="
                "'daily-native-v1' or 'aml-competition-v1'"
            ) from exc
        histories: list[HistoryCase] = []
        queries: list[QueryCase] = []
        for row in rows:
            conversation_id = str(row["conversation_id"])
            history_id = f"beam:{profile.profile_id}:{conversation_id}"
            events: list[HistoryEvent] = []
            chat_id_to_event: dict[str, str] = {}
            for session_index, session in enumerate(row.get("chat", ())):
                if isinstance(session, Mapping):
                    messages = session.get("messages", session.get("turns", ()))
                    batch_time_anchor = str(session.get("time_anchor", "") or "")
                else:
                    messages = session
                    batch_time_anchor = ""
                for message_index, message in enumerate(_flatten_messages(messages)):
                    chat_id = str(message.get("id", message.get("index", message_index)))
                    event_id = f"{history_id}:s{session_index}:m{chat_id}"
                    chat_id_to_event[chat_id] = event_id
                    events.append(
                        HistoryEvent(
                            event_id=event_id,
                            turn_id=chat_id,
                            session_id=f"{history_id}:s{session_index}",
                            role=str(message.get("role", "unknown")),
                            content=str(message.get("content", "")),
                            timestamp=(
                                str(message.get("time_anchor", "") or "")
                                or batch_time_anchor
                                or None
                            ),
                            metadata={
                                "question_type": str(message.get("question_type", "")),
                                "index": str(message.get("index", "")),
                            },
                        )
                    )
            if not events:
                raise ValueError(f"BEAM conversation has no events: {conversation_id}")
            histories.append(
                HistoryCase(
                    history_id=history_id,
                    dataset_id=self.source_id,
                    source_version=self.source_version,
                    context_profile_id=profile.profile_id,
                    scope_org="beam",
                    scope_user=history_id,
                    events=tuple(events),
                    metadata={
                        "conversation_id": conversation_id,
                        "length_profile": profile.profile_id,
                    },
                )
            )
            probes = _probe_mapping(row["probing_questions"])
            for ability, questions in probes.items():
                raw_family = str(ability)
                mapping = self.family_map.map(self.source_id, raw_family)
                for probe_index, probe in enumerate(questions):
                    source_chat_ids = _collect_ids(probe.get("source_chat_ids", ()))
                    evidence = tuple(
                        sorted(
                            chat_id_to_event[item]
                            for item in source_chat_ids
                            if item in chat_id_to_event
                        )
                    )
                    unmapped = tuple(sorted(source_chat_ids - set(chat_id_to_event)))
                    gold = str(
                        probe.get("answer")
                        or probe.get("ideal_answer")
                        or probe.get("ideal_response")
                        or probe.get("ideal_summary")
                        or ""
                    )
                    rubric = tuple(
                        str(item) for item in probe.get("rubric", ())
                    )
                    contract = ResponseContract.OPEN_ENDED
                    if raw_family == "abstention":
                        contract = ResponseContract.ABSTENTION
                    elif raw_family == "contradiction_resolution":
                        contract = ResponseContract.CLARIFICATION
                    elif raw_family == "summarization":
                        contract = ResponseContract.SUMMARY
                    elif raw_family == "event_ordering":
                        contract = ResponseContract.ORDERING
                    queries.append(
                        QueryCase(
                            query_id=f"{history_id}:{raw_family}:{probe_index}",
                            history_id=history_id,
                            question=str(probe["question"]),
                            canonical_family=mapping.family,
                            raw_family=raw_family,
                            response_contract=contract,
                            evaluation=EvaluationSpec(
                                profile_id=evaluation_profile,
                                qa_prompt_profile_id=qa_prompt_profile,
                                reference_answers=((gold,) if gold else ()),
                                rubric_items=rubric,
                                metadata={
                                    "ability": raw_family,
                                    "difficulty": str(
                                        probe.get("difficulty", "")
                                    ),
                                    "question_type": str(
                                        probe.get("question_type", "")
                                    ),
                                    "expected_compliance": str(
                                        probe.get("expected_compliance", "")
                                    ),
                                    "instruction_being_tested": str(
                                        probe.get("instruction_being_tested", "")
                                    ),
                                    "compliance_indicators": list(
                                        probe.get("compliance_indicators", ())
                                    ),
                                    "non_compliance_signs": list(
                                        probe.get("non_compliance_signs", ())
                                    ),
                                    "bullet_points_covered": probe.get(
                                        "bullet_points_covered"
                                    ),
                                    "key_elements_tested": list(
                                        probe.get("key_elements_tested", ())
                                    ),
                                },
                            ),
                            evidence_event_ids=evidence,
                            tags={
                                "ability": raw_family,
                                "difficulty": str(probe.get("difficulty", "")),
                                "question_type": str(probe.get("question_type", "")),
                            },
                            metadata={
                                "probe_index": probe_index,
                                "unmapped_source_chat_ids": list(unmapped),
                                "mapping_rule_id": mapping.rule_id,
                            },
                        )
                    )
        bundle = BenchmarkBundle(
            source_id=self.source_id,
            source_version=self.source_version,
            mapping_version=self.family_map.version,
            context_profile=profile,
            histories=tuple(histories),
            queries=tuple(queries),
        )
        return select_source_bundle(bundle, request)


__all__ = ["BEAM_CONTEXT_PROFILES", "BEAMSource"]
