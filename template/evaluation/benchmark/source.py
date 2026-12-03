"""Explicit dataset source registry and selection request contracts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from ..contracts.specs import ContractError
from .selection import SAMPLING_ALGORITHM_VERSION, select_query_first


class SourceRegistryError(ValueError):
    """Dataset source registration or resolution failed."""


@dataclass(frozen=True)
class Capability:
    domain: str
    families: frozenset[TaskFamily]
    required_inputs: frozenset[str]
    protocols: frozenset[str]
    context_profiles: Mapping[str, ContextProfile] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.domain:
            raise ContractError("capability domain must be non-empty")
        if any(not isinstance(family, TaskFamily) for family in self.families):
            raise ContractError("capability families must be TaskFamily values")
        if any(not item for item in self.required_inputs):
            raise ContractError("capability required_inputs must be non-empty strings")
        if any(not item for item in self.protocols):
            raise ContractError("capability protocols must be non-empty strings")
        if not self.context_profiles:
            raise ContractError("capability must declare at least one context profile")
        for profile_id, profile in self.context_profiles.items():
            if not isinstance(profile_id, str) or profile_id != profile.profile_id:
                raise ContractError("context profile mapping key differs from profile id")
            if not isinstance(profile, ContextProfile):
                raise ContractError("context profiles must contain ContextProfile values")


@dataclass(frozen=True)
class SourceSelectionRequest:
    context_profile_id: str
    family_query_quotas: Mapping[str, int]
    selection_key: str
    options: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.context_profile_id:
            raise ContractError("context_profile_id must be non-empty")
        if not self.family_query_quotas:
            raise ContractError("family_query_quotas must be non-empty")
        if not self.selection_key:
            raise ContractError("selection_key must be non-empty")
        if not isinstance(self.options, Mapping) or any(
            not isinstance(key, str) for key in self.options
        ):
            raise ContractError("source selection options must be a string-keyed mapping")


class DatasetSource(Protocol):
    source_id: str
    source_version: str

    def capabilities(self) -> Capability:
        ...

    def default_task_bindings(self) -> Mapping[TaskFamily, str]:
        ...

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        ...


def select_source_bundle(
    bundle: BenchmarkBundle,
    request: SourceSelectionRequest,
    *,
    sampling_algorithm_version: str = SAMPLING_ALGORITHM_VERSION,
) -> SelectedBenchmarkBundle:
    if request.context_profile_id != bundle.context_profile.profile_id:
        raise SourceRegistryError(
            f"requested context profile {request.context_profile_id!r} does not match "
            f"bundle profile {bundle.context_profile.profile_id!r}"
        )
    common = dict(
        source_id=bundle.source_id,
        source_version=bundle.source_version,
        mapping_version=bundle.mapping_version,
        context_profile=bundle.context_profile,
        sampling_algorithm_version=sampling_algorithm_version,
    )
    histories, queries = bundle.histories, bundle.queries
    if "selection_pool" in request.options:
        pool = request.options["selection_pool"]
        if (not isinstance(pool, Mapping) or set(pool) != {"selection_key", "family_query_quotas"}
                or not isinstance(pool["selection_key"], str) or not pool["selection_key"]
                or not isinstance(pool["family_query_quotas"], Mapping) or not pool["family_query_quotas"]):
            raise SourceRegistryError("selection_pool requires a selection_key and family_query_quotas")
        baseline = select_query_first(histories, queries, pool["family_query_quotas"],
                                      selection_key=pool["selection_key"], **common)
        histories, queries = baseline.histories, baseline.queries
    return select_query_first(histories, queries, request.family_query_quotas,
                              selection_key=request.selection_key, **common)


def parse_sampling_config(
    config: Mapping[str, Any],
    *,
    selection_key: str | None = None,
) -> dict[str, SourceSelectionRequest]:
    """Parse the nested source/context-profile/family-quota sampling config."""

    if not isinstance(config, Mapping):
        raise SourceRegistryError("sampling config must be a mapping")
    if "sampling" in config:
        config = config["sampling"]
        if not isinstance(config, Mapping):
            raise SourceRegistryError("sampling config must be a mapping")
    unknown_fields = set(config) - {"selection_key", "sources"}
    if unknown_fields:
        raise SourceRegistryError(
            f"unknown sampling fields: {sorted(unknown_fields)}"
        )
    configured_selection_key = config.get("selection_key")
    if configured_selection_key is not None and (
        not isinstance(configured_selection_key, str) or not configured_selection_key
    ):
        raise SourceRegistryError("sampling selection_key must be a non-empty string")
    if (
        selection_key is not None
        and configured_selection_key is not None
        and selection_key != configured_selection_key
    ):
        raise SourceRegistryError(
            "sampling selection_key differs from the configured value"
        )
    effective_selection_key = configured_selection_key or selection_key
    if not effective_selection_key:
        raise SourceRegistryError("sampling selection_key is required")
    sources = config.get("sources")
    if not isinstance(sources, Mapping) or not sources:
        raise SourceRegistryError("sampling.sources must be a non-empty mapping")
    requests: dict[str, SourceSelectionRequest] = {}
    for source_id, raw in sources.items():
        if not isinstance(source_id, str) or not source_id or not isinstance(raw, Mapping):
            raise SourceRegistryError("sampling sources must map ids to mappings")
        unknown = set(raw) - {"context_profile_id", "family_query_quotas", "options"}
        if unknown:
            raise SourceRegistryError(
                f"unknown sampling fields for {source_id}: {sorted(unknown)}"
            )
        try:
            context_profile_id = str(raw["context_profile_id"])
            quotas = raw["family_query_quotas"]
        except KeyError as exc:
            raise SourceRegistryError(
                f"sampling source {source_id} is missing {exc.args[0]}"
            ) from exc
        options = raw.get("options", {})
        if not isinstance(options, Mapping):
            raise SourceRegistryError(f"sampling options for {source_id} must be a mapping")
        requests[source_id] = SourceSelectionRequest(
            context_profile_id=context_profile_id,
            family_query_quotas=dict(quotas),
            selection_key=f"{effective_selection_key}:{source_id}",
            options=dict(options),
        )
    return requests


class SourceRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., DatasetSource]] = {}

    def register(
        self,
        source_id: str,
        factory: Callable[..., DatasetSource],
    ) -> None:
        if not source_id or not callable(factory):
            raise SourceRegistryError("source id and factory are required")
        if source_id in self._factories:
            raise SourceRegistryError(f"dataset source already registered: {source_id}")
        self._factories[source_id] = factory

    def create(self, source_id: str, **kwargs: Any) -> DatasetSource:
        try:
            factory = self._factories[source_id]
        except KeyError as exc:
            raise SourceRegistryError(f"unknown dataset source: {source_id}") from exc
        source = factory(**kwargs)
        if source.source_id != source_id:
            raise SourceRegistryError(
                f"source factory {source_id!r} returned source {source.source_id!r}"
            )
        return source

    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))


SOURCE_REGISTRY = SourceRegistry()


__all__ = [
    "Capability",
    "DatasetSource",
    "SOURCE_REGISTRY",
    "SourceRegistry",
    "SourceRegistryError",
    "SourceSelectionRequest",
    "parse_sampling_config",
    "select_source_bundle",
]
