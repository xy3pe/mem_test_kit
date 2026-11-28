"""Canonical multi-dataset source adapter for the existing LongMemEval parser."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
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
from ..core.types import Dataset
from ..contracts.qa_prompt_profiles import get_qa_prompt_profile
from ..contracts.specs import ContractError, canonical_json_bytes
from .source import (
    Capability,
    SourceRegistryError,
    SourceSelectionRequest,
    select_source_bundle,
)
from .task_family import DEFAULT_TASK_FAMILY_MAP, TaskFamilyMap


LONGMEMEVAL_CONTEXT_PROFILES = {
    "evidence_only": ContextProfile(
        "evidence_only", "oracle", None, "LongMemEval oracle evidence-only split"
    ),
    "longmemeval_s": ContextProfile(
        "longmemeval_s", "s", None, "LongMemEval official S split"
    ),
    "longmemeval_m": ContextProfile(
        "longmemeval_m", "m", None, "LongMemEval official M split"
    ),
}


class LongMemEvalSource:
    source_id = "longmemeval"

    def __init__(
        self,
        *,
        source_version: str,
        datasets: Mapping[str, Dataset],
        family_map: TaskFamilyMap = DEFAULT_TASK_FAMILY_MAP,
    ) -> None:
        if not source_version:
            raise ValueError("LongMemEval source_version must be non-empty")
        unknown = set(datasets) - set(LONGMEMEVAL_CONTEXT_PROFILES)
        if unknown:
            raise ValueError(f"unknown LongMemEval context profiles: {sorted(unknown)}")
        if not datasets:
            raise ValueError("LongMemEval source requires at least one context profile")
        self.source_version = source_version
        self.datasets = dict(datasets)
        self.family_map = family_map

    def capabilities(self) -> Capability:
        families = {
            TaskFamily.SINGLE_FACT_RECALL,
            TaskFamily.MULTI_FACT_SYNTHESIS,
            TaskFamily.TEMPORAL_REASONING,
            TaskFamily.KNOWLEDGE_UPDATE,
            TaskFamily.PREFERENCE_PERSONALIZATION,
            TaskFamily.ABSTENTION,
        }
        return Capability(
            domain="text",
            families=frozenset(families),
            required_inputs=frozenset({"text"}),
            protocols=frozenset(self.default_task_bindings().values()),
            context_profiles={
                profile_id: LONGMEMEVAL_CONTEXT_PROFILES[profile_id]
                for profile_id in self.datasets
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
        }

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        try:
            profile = LONGMEMEVAL_CONTEXT_PROFILES[request.context_profile_id]
        except KeyError as exc:
            raise SourceRegistryError(
                f"unknown LongMemEval context profile: {request.context_profile_id}"
            ) from exc
        dataset = self.datasets.get(profile.profile_id)
        if dataset is None:
            raise SourceRegistryError(
                f"LongMemEval context profile is not loaded: {profile.profile_id}"
            )
        evaluation_profile = str(
            request.options.get("evaluation_profile", "")
        ).strip()
        if evaluation_profile != "longmemeval-cleaned-2025-09":
            raise SourceRegistryError(
                "LongMemEval requires evaluation_profile="
                "'longmemeval-cleaned-2025-09'"
            )
        qa_prompt_profile = str(
            request.options.get("qa_prompt_profile", "")
        ).strip()
        try:
            get_qa_prompt_profile(self.source_id, qa_prompt_profile)
        except ContractError as exc:
            raise SourceRegistryError(
                "LongMemEval requires qa_prompt_profile="
                "'daily-native-v1' or 'aml-competition-v1'"
            ) from exc
        bundle = self._bundle(
            dataset,
            profile,
            evaluation_profile,
            qa_prompt_profile,
        )
        return select_source_bundle(bundle, request)

    def _bundle(
        self,
        dataset: Dataset,
        profile: ContextProfile,
        evaluation_profile: str,
        qa_prompt_profile: str,
    ) -> BenchmarkBundle:
        seeds = list(dataset.seeds())
        queries = list(dataset.queries())
        events_by_history: dict[str, dict[str, HistoryEvent]] = defaultdict(dict)
        history_metadata: dict[str, dict[str, Any]] = {}
        for seed in seeds:
            history_id = str(seed.scope.user)
            event = HistoryEvent(
                event_id=seed.key,
                turn_id=seed.key,
                session_id=seed.source_session_id or "unknown",
                role=str(seed.metadata.get("role", "unknown")),
                content=seed.content,
                timestamp=(seed.occurred_at.isoformat() if seed.occurred_at else None),
                metadata=dict(seed.metadata),
            )
            existing = events_by_history[history_id].get(event.event_id)
            if existing is None or canonical_json_bytes(event) < canonical_json_bytes(existing):
                events_by_history[history_id][event.event_id] = event
            history_metadata.setdefault(
                history_id,
                {
                    "dataset_id": getattr(dataset, "name", "longmemeval"),
                    "scope_org": seed.scope.org,
                    "question_type": seed.question_type,
                },
            )
        histories = tuple(
            HistoryCase(
                history_id=history_id,
                dataset_id=self.source_id,
                source_version=self.source_version,
                context_profile_id=profile.profile_id,
                scope_org=str(history_metadata[history_id]["scope_org"]),
                scope_user=history_id,
                events=tuple(sorted(events.values(), key=lambda item: item.event_id)),
                metadata=history_metadata[history_id],
            )
            for history_id, events in sorted(events_by_history.items())
        )

        canonical_queries: list[QueryCase] = []
        for query in sorted(queries, key=lambda item: item.query_id):
            metadata = dict(query.metadata)
            raw_family = str(metadata.get("question_type", ""))
            abstention = str(metadata.get("abstention", "false")).lower() == "true"
            mapping = self.family_map.map(
                self.source_id,
                raw_family,
                {**metadata, "abstention": abstention},
            )
            answer_session_ids = tuple(
                item.strip()
                for item in str(metadata.get("answer_session_ids", "")).split(",")
                if item.strip()
            )
            canonical_queries.append(
                QueryCase(
                    query_id=query.query_id,
                    history_id=query.scope.user,
                    question=query.text,
                    canonical_family=mapping.family,
                    raw_family=raw_family,
                    response_contract=(
                        ResponseContract.ABSTENTION
                        if mapping.family == TaskFamily.ABSTENTION
                        else ResponseContract.OPEN_ENDED
                    ),
                    question_time=(
                        query.as_of.isoformat()
                        if query.as_of is not None
                        else str(metadata.get("question_date", "")) or None
                    ),
                    evaluation=EvaluationSpec(
                        profile_id=evaluation_profile,
                        qa_prompt_profile_id=qa_prompt_profile,
                        reference_answers=(
                            (query.expected_answer,)
                            if query.expected_answer
                            else ()
                        ),
                        metadata={
                            "question_type": raw_family,
                            "abstention": abstention,
                        },
                    ),
                    evidence_event_ids=tuple(sorted(query.relevant_keys)),
                    answer_session_ids=answer_session_ids,
                    tags={
                        "question_type": raw_family,
                        "abstention": abstention,
                        "bucket": str(metadata.get("bucket", raw_family)),
                    },
                    metadata={**metadata, "mapping_rule_id": mapping.rule_id},
                )
            )
        return BenchmarkBundle(
            source_id=self.source_id,
            source_version=self.source_version,
            mapping_version=self.family_map.version,
            context_profile=profile,
            histories=histories,
            queries=tuple(canonical_queries),
        )


__all__ = ["LONGMEMEVAL_CONTEXT_PROFILES", "LongMemEvalSource"]
