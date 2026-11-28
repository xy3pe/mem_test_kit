"""Canonical LoCoMo Refined source adapter."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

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


_DATE_FORMAT = "%I:%M %p on %d %B, %Y"


def _parse_session_datetime(
    value: str, *, sample_id: str, session_index: object
) -> str:
    try:
        parsed = datetime.strptime(value.strip(), _DATE_FORMAT)
    except (AttributeError, ValueError) as exc:
        raise ValueError(
            "LoCoMo session date_time must match "
            f"{_DATE_FORMAT!r}: sample={sample_id!r} "
            f"session={session_index!r} value={value!r}"
        ) from exc
    return parsed.isoformat()


LOCOMO_CONTEXT_PROFILES = {
    "full": ContextProfile(
        "full", "conversations.jsonl", None, "Complete LoCoMo conversation history"
    )
}


class LoCoMoRefinedSource:
    source_id = "locomo_refined"

    def __init__(
        self,
        *,
        source_version: str,
        questions_path: str | Path,
        conversations_path: str | Path,
        family_map: TaskFamilyMap = DEFAULT_TASK_FAMILY_MAP,
    ) -> None:
        self.source_version = source_version
        self.questions_path = Path(questions_path)
        self.conversations_path = Path(conversations_path)
        self.family_map = family_map

    def capabilities(self) -> Capability:
        return Capability(
            domain="text",
            families=frozenset(
                {
                    TaskFamily.SINGLE_FACT_RECALL,
                    TaskFamily.MULTI_FACT_SYNTHESIS,
                    TaskFamily.TEMPORAL_REASONING,
                    TaskFamily.INFERENTIAL_REASONING,
                }
            ),
            required_inputs=frozenset({"text"}),
            protocols=frozenset(self.default_task_bindings().values()),
            context_profiles=LOCOMO_CONTEXT_PROFILES,
        )

    def default_task_bindings(self) -> Mapping[TaskFamily, str]:
        return {
            TaskFamily.SINGLE_FACT_RECALL: "open_qa.v1",
            TaskFamily.MULTI_FACT_SYNTHESIS: "open_qa.v1",
            TaskFamily.TEMPORAL_REASONING: "temporal.v1",
            TaskFamily.INFERENTIAL_REASONING: "grounded_inference.v1",
        }

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        if request.context_profile_id != "full":
            raise ValueError(f"unknown LoCoMo context profile: {request.context_profile_id}")
        evaluation_profile = str(
            request.options.get("evaluation_profile", "")
        ).strip()
        if evaluation_profile != "locomo-refined-v1.0.0":
            raise ValueError(
                "LoCoMo Refined requires evaluation_profile="
                "'locomo-refined-v1.0.0'"
            )
        qa_prompt_profile = str(
            request.options.get("qa_prompt_profile", "")
        ).strip()
        try:
            get_qa_prompt_profile(self.source_id, qa_prompt_profile)
        except ContractError as exc:
            raise ValueError(
                "LoCoMo Refined requires qa_prompt_profile="
                "'daily-native-v1' or 'aml-competition-v1'"
            ) from exc
        conversations = {}
        for line in self.conversations_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                conversations[str(row["sample_id"])] = row
        histories: list[HistoryCase] = []
        reference_dates: dict[str, str] = {}
        for sample_id, conversation in sorted(conversations.items()):
            events: list[HistoryEvent] = []
            first_session_timestamp: str | None = None
            for session in conversation.get("sessions", []):
                session_id = f"D{session.get('session_index', '')}"
                timestamp = _parse_session_datetime(
                    str(session.get("date_time", "")),
                    sample_id=sample_id,
                    session_index=session.get("session_index"),
                )
                if first_session_timestamp is None:
                    first_session_timestamp = timestamp
                for message in session.get("messages", []):
                    event_id = str(message.get("dia_id", ""))
                    if not event_id:
                        continue
                    content = f"[{message.get('speaker', 'unknown')}]: {message.get('text', '')}"
                    caption = str(message.get("blip_caption", "") or "")
                    if caption:
                        content += f" [caption] {caption}"
                    image_query = str(message.get("query", "") or "")
                    if image_query:
                        content += f" [query] {image_query}"
                    events.append(
                        HistoryEvent(
                            event_id=event_id,
                            turn_id=event_id,
                            session_id=session_id,
                            role=str(message.get("role", "unknown")),
                            content=content,
                            timestamp=timestamp,
                            metadata={
                                "speaker": str(message.get("speaker", "")),
                                "images": list(message.get("images", ())),
                                "has_multimodal_context": bool(
                                    message.get("has_multimodal_context", False)
                                ),
                            },
                        )
                    )
            if first_session_timestamp is not None:
                reference_dates[sample_id] = datetime.fromisoformat(
                    first_session_timestamp
                ).strftime("%B %d, %Y")
            if events:
                histories.append(
                    HistoryCase(
                        history_id=sample_id,
                        dataset_id=self.source_id,
                        source_version=self.source_version,
                        context_profile_id="full",
                        scope_org="locomo_refined",
                        scope_user=sample_id,
                        events=tuple(events),
                        metadata={
                            "speaker_a": conversation.get("speaker_a", ""),
                            "speaker_b": conversation.get("speaker_b", ""),
                            "session_count": conversation.get("session_count", 0),
                        },
                    )
                )
        queries: list[QueryCase] = []
        for line in self.questions_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            raw_family = str(row.get("category", ""))
            mapping = self.family_map.map(
                self.source_id,
                raw_family,
                {"is_multi_modality": bool(row.get("is_multi_modality", False))},
            )
            queries.append(
                QueryCase(
                    query_id=str(row["qa_id"]),
                    history_id=str(row["sample_id"]),
                    question=str(row["question"]),
                    canonical_family=mapping.family,
                    raw_family=raw_family,
                    response_contract=ResponseContract.OPEN_ENDED,
                    question_time=reference_dates.get(str(row["sample_id"])),
                    evaluation=EvaluationSpec(
                        profile_id=evaluation_profile,
                        qa_prompt_profile_id=qa_prompt_profile,
                        reference_answers=tuple(
                            str(item) for item in row.get("answer", ())
                        ),
                        metadata={
                            "category": raw_family,
                            "is_multi_modality": bool(
                                row.get("is_multi_modality", False)
                            ),
                        },
                    ),
                    evidence_event_ids=tuple(
                        dict.fromkeys(str(item) for item in row.get("evidence", ()))
                    ),
                    tags={
                        "category": raw_family,
                        "is_multi_modality": bool(row.get("is_multi_modality", False)),
                    },
                    metadata={
                        "evidence_message_count": len(row.get("evidence", ())),
                        "mapping_rule_id": mapping.rule_id,
                    },
                )
            )
        bundle = BenchmarkBundle(
            source_id=self.source_id,
            source_version=self.source_version,
            mapping_version=self.family_map.version,
            context_profile=LOCOMO_CONTEXT_PROFILES["full"],
            histories=tuple(histories),
            queries=tuple(queries),
        )
        return select_source_bundle(bundle, request)


__all__ = ["LOCOMO_CONTEXT_PROFILES", "LoCoMoRefinedSource"]
