"""Pydantic v2 request models for task lifecycle and profile-based launch."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class TaskCreateRequest(BaseModel):
    """Payload for creating a new task draft."""

    model_config = ConfigDict(extra="allow")

    name: str | None = None
    subject_id: str | None = None
    sample: Any = None
    daily_routine: bool | None = None
    routine_target_id: str | None = None


class TaskSaveRequest(BaseModel):
    """Payload for updating a draft task."""

    model_config = ConfigDict(extra="allow")

    name: str | None = None
    subject_id: str | None = None


class TaskStartRequest(BaseModel):
    """Payload for starting a draft task."""

    model_config = ConfigDict(extra="allow")

    config: dict[str, Any] | None = None
    key: str = ""
    service_keys: dict[str, str] = Field(default_factory=dict)


class TaskRoutineRequest(BaseModel):
    """Payload for toggling a task's daily routine enrollment."""

    enabled: bool


class SweepPreviewRequest(BaseModel):
    """Payload for previewing 1D parameter sweep variants."""

    profile_id: str = ""
    param_key: str = ""
    values: list[Any] = Field(default_factory=list)


class LaunchRequest(BaseModel):
    """4-dimension launch payload for single task or multi-profile suite."""

    model_config = ConfigDict(extra="allow")

    profile_ids: list[str] = Field(default_factory=list)
    model_profile_id: str | None = None
    sample: Any = "mini"
    sut_source: dict[str, Any] | None = None
    runtime: dict[str, Any] = Field(default_factory=dict)
    service_keys: dict[str, str] | None = None
    sweep: dict[str, Any] | None = None
    deadline_at: str = ""
    name: str = ""
