"""Shared QA prompt-profile identity contracts."""

from __future__ import annotations

from dataclasses import dataclass

from mem_eval.common.contracts.serialization import ContractError

DAILY_NATIVE_PROFILE_ID = "daily-native-v1"
AML_COMPETITION_PROFILE_ID = "aml-competition-v1"

SUPPORTED_QA_PROMPT_PROFILES = frozenset({DAILY_NATIVE_PROFILE_ID, AML_COMPETITION_PROFILE_ID})
SUPPORTED_QA_PROMPT_SOURCES = frozenset({"locomo_refined", "longmemeval", "personamem", "beam"})


@dataclass(frozen=True)
class QAPromptProfile:
    source_id: str
    profile_id: str

    def __post_init__(self) -> None:
        if self.source_id not in SUPPORTED_QA_PROMPT_SOURCES:
            raise ContractError(f"unsupported QA prompt source: {self.source_id!r}")
        if self.profile_id not in SUPPORTED_QA_PROMPT_PROFILES:
            raise ContractError(f"unsupported QA prompt profile: {self.profile_id!r}")


def get_qa_prompt_profile(source_id: str, profile_id: str) -> QAPromptProfile:
    """Validate and return a QAPromptProfile for ``source_id`` and ``profile_id``."""
    return QAPromptProfile(source_id=source_id, profile_id=profile_id)


__all__ = [
    "AML_COMPETITION_PROFILE_ID",
    "DAILY_NATIVE_PROFILE_ID",
    "QAPromptProfile",
    "SUPPORTED_QA_PROMPT_PROFILES",
    "SUPPORTED_QA_PROMPT_SOURCES",
    "get_qa_prompt_profile",
]
