"""Exact source/profile resolver for dataset-native evaluation protocols."""

from __future__ import annotations

from mem_eval.common.contracts.benchmark import QueryCase
from mem_eval.common.contracts.task_protocol import TaskBinding, TaskProtocol
from mem_eval.model_access.dataset_protocols.beam import PROFILE_ID as BEAM_PROFILE
from mem_eval.model_access.dataset_protocols.beam import BEAMProtocol
from mem_eval.model_access.dataset_protocols.daily_v1_en import (
    GROUPMEMBENCH_EVAL_PROFILE,
    GROUPMEMBENCH_QA_PROFILE,
    HALUMEM_EVAL_PROFILE,
    HALUMEM_QA_PROFILE,
    GroupMemBenchProtocol,
    HaluMemProtocol,
)
from mem_eval.model_access.dataset_protocols.daily_v1_zh import (
    DAILY_ZH_QA_PROFILE,
    LIFEBENCH_ZH_EVAL_PROFILE,
    PERLTQA_ZH_EVAL_PROFILE,
    TIMLMEMBENCH_ZH_EVAL_PROFILE,
    LifeBenchZhProtocol,
    PerLTQAZhProtocol,
    TimlMemBenchZhProtocol,
)
from mem_eval.model_access.dataset_protocols.locomo_refined import PROFILE_ID as LOCOMO_PROFILE
from mem_eval.model_access.dataset_protocols.locomo_refined import LoCoMoRefinedProtocol
from mem_eval.model_access.dataset_protocols.longmemeval import PROFILE_ID as LONGMEMEVAL_PROFILE
from mem_eval.model_access.dataset_protocols.longmemeval import LongMemEvalProtocol
from mem_eval.model_access.dataset_protocols.personamem import (
    MCQ_PROFILE_ID as PERSONAMEM_MCQ_PROFILE,
)
from mem_eval.model_access.dataset_protocols.personamem import (
    OPEN_ENDED_PROFILE_ID as PERSONAMEM_OPEN_ENDED_PROFILE,
)
from mem_eval.model_access.dataset_protocols.personamem import (
    PersonaMemMCQProtocol,
    PersonaMemOpenEndedProtocol,
)
from mem_eval.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_COMPETITION_PROFILE_ID,
    DAILY_NATIVE_PROFILE_ID,
    get_qa_prompt_profile,
)


class DatasetProtocolResolutionError(ValueError):
    """A formal query cannot be resolved to an exact dataset protocol."""


class DatasetProtocolResolver:
    """Exact lookup table mapping (source_id, eval_profile, qa_prompt_profile) to protocol."""

    def __init__(self) -> None:
        self._profiles: dict[tuple[str, str, str], TaskProtocol] = {}
        for prompt_profile_id in (DAILY_NATIVE_PROFILE_ID, AML_COMPETITION_PROFILE_ID):
            self.register(
                "longmemeval",
                LONGMEMEVAL_PROFILE,
                prompt_profile_id,
                LongMemEvalProtocol(get_qa_prompt_profile("longmemeval", prompt_profile_id)),
            )
            self.register(
                "locomo_refined",
                LOCOMO_PROFILE,
                prompt_profile_id,
                LoCoMoRefinedProtocol(get_qa_prompt_profile("locomo_refined", prompt_profile_id)),
            )
            for evaluation_profile, protocol_type in (
                (PERSONAMEM_MCQ_PROFILE, PersonaMemMCQProtocol),
                (PERSONAMEM_OPEN_ENDED_PROFILE, PersonaMemOpenEndedProtocol),
            ):
                self.register(
                    "personamem",
                    evaluation_profile,
                    prompt_profile_id,
                    protocol_type(get_qa_prompt_profile("personamem", prompt_profile_id)),
                )
            self.register(
                "beam",
                BEAM_PROFILE,
                prompt_profile_id,
                BEAMProtocol(get_qa_prompt_profile("beam", prompt_profile_id)),
            )
        self.register(
            "groupmembench",
            GROUPMEMBENCH_EVAL_PROFILE,
            GROUPMEMBENCH_QA_PROFILE,
            GroupMemBenchProtocol(),
        )
        self.register(
            "halumem",
            HALUMEM_EVAL_PROFILE,
            HALUMEM_QA_PROFILE,
            HaluMemProtocol(),
        )
        self.register(
            "lifebench_zh",
            LIFEBENCH_ZH_EVAL_PROFILE,
            DAILY_ZH_QA_PROFILE,
            LifeBenchZhProtocol(),
        )
        self.register(
            "perltqa_zh",
            PERLTQA_ZH_EVAL_PROFILE,
            DAILY_ZH_QA_PROFILE,
            PerLTQAZhProtocol(),
        )
        self.register(
            "timlmembench_zh",
            TIMLMEMBENCH_ZH_EVAL_PROFILE,
            DAILY_ZH_QA_PROFILE,
            TimlMemBenchZhProtocol(),
        )

    def register(
        self,
        source_id: str,
        profile_id: str,
        qa_prompt_profile_id: str,
        protocol: TaskProtocol,
    ) -> None:
        key = (source_id, profile_id, qa_prompt_profile_id)
        if key in self._profiles:
            raise DatasetProtocolResolutionError(
                "dataset protocol already registered: "
                f"{source_id}/{profile_id}/{qa_prompt_profile_id}"
            )
        self._profiles[key] = protocol

    def resolve(self, query: QueryCase, *, source_id: str) -> tuple[TaskProtocol, TaskBinding]:
        profile_id = query.evaluation.profile_id
        qa_prompt_profile_id = query.evaluation.qa_prompt_profile_id
        try:
            protocol = self._profiles[(source_id, profile_id, qa_prompt_profile_id)]
        except KeyError as exc:
            raise DatasetProtocolResolutionError(
                f"no exact protocol for source={source_id!r} "
                f"profile={profile_id!r} "
                f"qa_prompt_profile={qa_prompt_profile_id!r}"
            ) from exc
        return protocol, TaskBinding(
            requested_protocol=protocol.protocol_id,
            resolved_protocol=protocol.protocol_id,
            fallback_reason=None,
            fallback_source=None,
            protocol_version=protocol.protocol_version,
            qa_prompt_profile_id=qa_prompt_profile_id,
        )

    def profiles(self) -> tuple[tuple[str, str, str], ...]:
        return tuple(sorted(self._profiles))


DEFAULT_DATASET_PROTOCOL_RESOLVER = DatasetProtocolResolver()


__all__ = [
    "DEFAULT_DATASET_PROTOCOL_RESOLVER",
    "DatasetProtocolResolutionError",
    "DatasetProtocolResolver",
]
