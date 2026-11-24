"""Exact source/profile resolver for dataset-native evaluation protocols."""

from __future__ import annotations

from ...contracts.benchmark import QueryCase
from ...contracts.task_protocol import TaskBinding, TaskProtocol
from .beam import BEAMProtocol, PROFILE_ID as BEAM_PROFILE
from .locomo_refined import LoCoMoRefinedProtocol, PROFILE_ID as LOCOMO_PROFILE
from .longmemeval import LongMemEvalProtocol, PROFILE_ID as LONGMEMEVAL_PROFILE
from .personamem import (
    MCQ_PROFILE_ID as PERSONAMEM_MCQ_PROFILE,
    OPEN_ENDED_PROFILE_ID as PERSONAMEM_OPEN_ENDED_PROFILE,
    PersonaMemMCQProtocol,
    PersonaMemOpenEndedProtocol,
)


class DatasetProtocolResolutionError(ValueError):
    """A formal query cannot be resolved to an exact dataset protocol."""


class DatasetProtocolResolver:
    def __init__(self) -> None:
        self._profiles: dict[tuple[str, str], TaskProtocol] = {}
        self.register("longmemeval", LONGMEMEVAL_PROFILE, LongMemEvalProtocol())
        self.register("locomo_refined", LOCOMO_PROFILE, LoCoMoRefinedProtocol())
        self.register("personamem", PERSONAMEM_MCQ_PROFILE, PersonaMemMCQProtocol())
        self.register(
            "personamem",
            PERSONAMEM_OPEN_ENDED_PROFILE,
            PersonaMemOpenEndedProtocol(),
        )
        self.register("beam", BEAM_PROFILE, BEAMProtocol())

    def register(self, source_id: str, profile_id: str, protocol: TaskProtocol) -> None:
        key = (source_id, profile_id)
        if key in self._profiles:
            raise DatasetProtocolResolutionError(
                f"dataset protocol already registered: {source_id}/{profile_id}"
            )
        self._profiles[key] = protocol

    def resolve(self, query: QueryCase, *, source_id: str) -> tuple[TaskProtocol, TaskBinding]:
        profile_id = query.evaluation.profile_id
        try:
            protocol = self._profiles[(source_id, profile_id)]
        except KeyError as exc:
            raise DatasetProtocolResolutionError(
                f"no exact protocol for source={source_id!r} "
                f"profile={profile_id!r}"
            ) from exc
        return protocol, TaskBinding(
            requested_protocol=protocol.protocol_id,
            resolved_protocol=protocol.protocol_id,
            fallback_reason=None,
            fallback_source=None,
            protocol_version=protocol.protocol_version,
        )

    def profiles(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._profiles))


DEFAULT_DATASET_PROTOCOL_RESOLVER = DatasetProtocolResolver()


__all__ = [
    "DEFAULT_DATASET_PROTOCOL_RESOLVER",
    "DatasetProtocolResolutionError",
    "DatasetProtocolResolver",
]
