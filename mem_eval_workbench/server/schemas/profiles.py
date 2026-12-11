"""Pydantic v2 request models for system profiles, model profiles, and canonical resolution."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class ModelProfileSaveRequest(BaseModel):
    """Payload for creating or updating a ModelProfile."""

    model_config = ConfigDict(extra="allow")

    name: str | None = None
    description: str | None = None
    roles: dict[str, Any] | None = None


class SystemProfileSaveRequest(BaseModel):
    """Payload for creating or updating a SystemProfile."""

    model_config = ConfigDict(extra="allow")

    name: str | None = None
    subject_id: str | None = None
    cutoff: int | None = None
    cutoffs: list[int] | None = None
    method: dict[str, Any] | None = None
    daily_routine: bool | None = None


class SystemProfileTextRequest(BaseModel):
    """Payload for converting between native SDK YAML and SystemProfile dict."""

    model_config = ConfigDict(extra="allow")

    yaml: str | None = None
    profile: dict[str, Any] | None = None
    subject: str = "agent_memory"
    access_mode: str = "sdk"


class CanonicalResolveRequest(BaseModel):
    """Payload for resolving canonical method configuration and fingerprint."""

    model_config = ConfigDict(extra="allow")

    base_preset: str | None = None
    engine: str | None = None
    access_mode: str | None = None
    feature_packs: list[str] | None = None
    overrides: dict[str, Any] | None = None
    legacy_method: dict[str, Any] | None = None
    cutoff: Any = 50
    cutoffs: list[Any] | None = None


class CanonicalFromYamlRequest(BaseModel):
    """Payload for importing canonical method configuration from full YAML."""

    model_config = ConfigDict(extra="allow")

    yaml: str = ""
    base_preset: str = "baseline_top50"
    engine: str = "in_memory"
    access_mode: str = "sdk"
    cutoff: Any = 50
    cutoffs: list[Any] | None = None


class CanonicalFromSdkRequest(BaseModel):
    """Payload for importing canonical method configuration from an SDK profile object."""

    model_config = ConfigDict(extra="allow")

    sdk_profile: dict[str, Any] | None = None
    base_preset: str = "baseline_top50"
    engine: str = "in_memory"
    access_mode: str = "sdk"
    current_method: dict[str, Any] | None = None
    cutoff: Any = 50
    cutoffs: list[Any] | None = None


class MemoryProfileConvertRequest(BaseModel):
    """Payload for bidirectional SDK profile YAML <-> structured conversion."""

    model_config = ConfigDict(extra="allow")

    yaml: str | None = None
    profile: dict[str, Any] | None = None
