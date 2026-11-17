"""Canonical PersonaMem-v2 source adapter."""

from __future__ import annotations

import ast
import csv
import json
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

from ..contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from .source import Capability, SourceSelectionRequest, select_source_bundle
from .task_family import DEFAULT_TASK_FAMILY_MAP, TaskFamilyMap


PERSONAMEM_CONTEXT_PROFILES = {
    "32k": ContextProfile("32k", "chat_history_32k_link", 32768, "PersonaMem 32K history"),
    "128k": ContextProfile("128k", "chat_history_128k_link", 131072, "PersonaMem 128K history"),
}


class PersonaMemSource:
    source_id = "personamem"

    def __init__(
        self,
        *,
        source_version: str,
        dataset_root: str | Path,
        benchmark_path: str | Path = "benchmark/text/benchmark.csv",
        family_map: TaskFamilyMap = DEFAULT_TASK_FAMILY_MAP,
    ) -> None:
        self.source_version = source_version
        self.dataset_root = Path(dataset_root)
        benchmark = Path(benchmark_path)
        self.benchmark_path = benchmark if benchmark.is_absolute() else self.dataset_root / benchmark
        self.family_map = family_map

    def capabilities(self) -> Capability:
        return Capability(
            domain="text",
            families=frozenset(
                {
                    TaskFamily.PREFERENCE_PERSONALIZATION,
                    TaskFamily.FORGET_COMPLIANCE,
                    TaskFamily.SENSITIVE_PROTECTION,
                    TaskFamily.OWNERSHIP_ATTRIBUTION,
                }
            ),
            required_inputs=frozenset({"text"}),
            protocols=frozenset(self.default_task_bindings().values()),
            context_profiles=PERSONAMEM_CONTEXT_PROFILES,
        )

    def default_task_bindings(self) -> Mapping[TaskFamily, str]:
        return {
            TaskFamily.PREFERENCE_PERSONALIZATION: "personalized.v1",
            TaskFamily.FORGET_COMPLIANCE: "forget.v1",
            TaskFamily.SENSITIVE_PROTECTION: "sensitive.v1",
            TaskFamily.OWNERSHIP_ATTRIBUTION: "ownership.v1",
        }

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        try:
            profile = PERSONAMEM_CONTEXT_PROFILES[request.context_profile_id]
        except KeyError as exc:
            raise ValueError(
                f"unknown PersonaMem context profile: {request.context_profile_id}"
            ) from exc
        policy = str(request.options.get("profile_policy", "dialogue_only"))
        if policy not in {"official_system_profile", "dialogue_only"}:
            raise ValueError(f"unsupported PersonaMem profile_policy: {policy}")
        response_contract = (
            ResponseContract.MCQ4
            if str(request.options.get("response_contract", "open_ended")) == "mcq4"
            else ResponseContract.OPEN_ENDED
        )
        with self.benchmark_path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        by_persona: dict[str, list[dict[str, str]]] = defaultdict(list)
        for row in rows:
            by_persona[str(row["persona_id"])].append(row)
        histories: list[HistoryCase] = []
        queries: list[QueryCase] = []
        for persona_id, persona_rows in sorted(by_persona.items()):
            relative_paths = {row[profile.source_variant] for row in persona_rows}
            if len(relative_paths) != 1:
                raise ValueError(
                    f"persona {persona_id} has multiple {profile.profile_id} histories"
                )
            relative_path = relative_paths.pop()
            history_path = self.dataset_root / relative_path
            raw_history = json.loads(history_path.read_text(encoding="utf-8"))
            messages = raw_history["chat_history"]
            events: list[HistoryEvent] = []
            for index, message in enumerate(messages):
                role = str(message.get("role", "unknown"))
                if policy == "dialogue_only" and role == "system":
                    continue
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                event_id = f"persona:{persona_id}:message:{index}"
                events.append(
                    HistoryEvent(
                        event_id=event_id,
                        turn_id=str(index),
                        session_id=f"persona:{persona_id}",
                        role=role,
                        content=content,
                        timestamp=None,
                        metadata={"message_index": index},
                    )
                )
            histories.append(
                HistoryCase(
                    history_id=persona_id,
                    dataset_id=self.source_id,
                    source_version=self.source_version,
                    context_profile_id=profile.profile_id,
                    scope_org="personamem",
                    scope_user=persona_id,
                    events=tuple(events),
                    metadata={
                        "profile_policy": policy,
                        "history_path": relative_path,
                        "total_messages": raw_history.get("metadata", {}).get("total_messages"),
                    },
                )
            )
            for row_index, row in enumerate(persona_rows):
                raw_family = str(row.get("pref_type", ""))
                sensitive = str(row.get("sensitive_info", "")).lower() == "true"
                mapping = self.family_map.map(
                    self.source_id,
                    raw_family,
                    {
                        "sensitive_info": sensitive,
                        "who": str(row.get("who", "")),
                        "updated": str(row.get("updated", "")).lower() == "true",
                    },
                )
                try:
                    user_query = json.loads(row["user_query"])
                except json.JSONDecodeError:
                    user_query = ast.literal_eval(row["user_query"])
                query_text = str(user_query.get("content", "")).strip()
                incorrect = json.loads(row.get("incorrect_answers") or "[]")
                queries.append(
                    QueryCase(
                        query_id=f"persona:{persona_id}:query:{row_index}",
                        history_id=persona_id,
                        question=query_text,
                        canonical_family=mapping.family,
                        raw_family=raw_family,
                        response_contract=response_contract,
                        gold=str(row.get("correct_answer", "")),
                        tags={
                            "pref_type": raw_family,
                            "who": str(row.get("who", "")),
                            "updated": str(row.get("updated", "")).lower() == "true",
                            "sensitive_info": sensitive,
                            "conversation_scenario": str(row.get("conversation_scenario", "")),
                        },
                        metadata={
                            "topic_query": str(row.get("topic_query", "")),
                            "preference": str(row.get("preference", "")),
                            "prev_pref": str(row.get("prev_pref", "")),
                            "incorrect_answers": incorrect,
                            "mapping_rule_id": mapping.rule_id,
                            "profile_policy": policy,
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


__all__ = ["PERSONAMEM_CONTEXT_PROFILES", "PersonaMemSource"]
