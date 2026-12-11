"""Explicit dataset source registry and selection request contracts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from mem_eval.benchmark.selection import (
    SAMPLING_ALGORITHM_VERSION,
    SelectionMetadata,
    select_query_first,
)
from mem_eval.common.contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    HistoryCase,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from mem_eval.common.contracts.serialization import ContractError, canonical_sha256

_ALLOWED_SAMPLING_FIELDS = frozenset(
    {"selection_key", "sources", "selection_kind", "is_smoke", "targeted_query_ids"}
)
_ALLOWED_SOURCE_FIELDS = frozenset(
    {"context_profile_id", "family_query_quotas", "options", "selection_key"}
)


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
        """Declare supported families, inputs, protocols, and context profiles."""

    def default_task_bindings(self) -> Mapping[TaskFamily, str]:
        """Return default task-protocol bindings by canonical family."""

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        """Materialize a deterministic SelectedBenchmarkBundle for ``request``."""


def _normalize_targeted_query_ids(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise SourceRegistryError(
            "sampling targeted_query_ids must be a non-empty list of query ids"
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise SourceRegistryError("sampling targeted_query_ids must contain non-empty strings")
        qid = item.strip()
        if qid not in seen:
            seen.add(qid)
            cleaned.append(qid)
    return tuple(cleaned)


def extract_targeted_query_ids(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Return normalized targeted_query_ids from a sampling config, or empty tuple."""
    if not isinstance(config, Mapping):
        raise SourceRegistryError("sampling config must be a mapping")
    body = config.get("sampling", config)
    if not isinstance(body, Mapping):
        raise SourceRegistryError("sampling config must be a mapping")
    raw = body.get("targeted_query_ids")
    if raw is None:
        return ()
    return _normalize_targeted_query_ids(raw)


def _apply_selection_pool(
    histories: Sequence[HistoryCase],
    queries: Sequence[QueryCase],
    pool: Any,
    bundle: BenchmarkBundle,
    sampling_algorithm_version: str,
) -> tuple[tuple[HistoryCase, ...], tuple[QueryCase, ...]]:
    if not isinstance(pool, Mapping) or set(pool) != {"selection_key", "family_query_quotas"}:
        raise SourceRegistryError("selection_pool requires a selection_key and family_query_quotas")
    key_ok = isinstance(pool["selection_key"], str) and bool(pool["selection_key"])
    quotas_ok = isinstance(pool["family_query_quotas"], Mapping) and bool(
        pool["family_query_quotas"]
    )
    if not key_ok or not quotas_ok:
        raise SourceRegistryError("selection_pool requires a selection_key and family_query_quotas")
    meta = SelectionMetadata(
        source_id=bundle.source_id,
        source_version=bundle.source_version,
        mapping_version=bundle.mapping_version,
        context_profile=bundle.context_profile,
        selection_key=pool["selection_key"],
        sampling_algorithm_version=sampling_algorithm_version,
    )
    baseline = select_query_first(histories, queries, pool["family_query_quotas"], metadata=meta)
    return baseline.histories, baseline.queries


def _select_targeted_queries(
    histories: Sequence[HistoryCase],
    queries: Sequence[QueryCase],
    request: SourceSelectionRequest,
    bundle: BenchmarkBundle,
    sampling_algorithm_version: str,
) -> SelectedBenchmarkBundle:
    targeted_qids = _normalize_targeted_query_ids(request.options["targeted_query_ids"])
    wanted = set(targeted_qids)
    kept_queries = tuple(query for query in queries if query.query_id in wanted)
    needed_hids = {query.history_id for query in kept_queries}
    kept_histories = tuple(history for history in histories if history.history_id in needed_hids)
    actual_counts = dict(
        sorted(Counter(query.canonical_family.value for query in kept_queries).items())
    )
    eligible_counts = dict(
        sorted(Counter(query.canonical_family.value for query in queries).items())
    )
    candidate_histories_by_family: dict[str, set[str]] = {}
    for query in queries:
        candidate_histories_by_family.setdefault(query.canonical_family.value, set()).add(
            query.history_id
        )
    selected_histories_by_family: dict[str, set[str]] = {}
    for query in kept_queries:
        selected_histories_by_family.setdefault(query.canonical_family.value, set()).add(
            query.history_id
        )
    families_per_history: Counter[str] = Counter()
    for history_id, _family in {
        (query.history_id, query.canonical_family.value) for query in kept_queries
    }:
        families_per_history[history_id] += 1
    diagnostics = SelectionDiagnostics(
        requested_query_count_by_family=dict(actual_counts),
        eligible_query_count_by_family=eligible_counts,
        actual_query_count_by_family=actual_counts,
        candidate_history_count_by_family={
            family: len(ids) for family, ids in sorted(candidate_histories_by_family.items())
        },
        selected_history_count_by_family={
            family: len(ids) for family, ids in sorted(selected_histories_by_family.items())
        },
        selected_history_count=len(kept_histories),
        history_reuse_count=sum(1 for count in families_per_history.values() if count > 1),
        sampling_algorithm_version=sampling_algorithm_version,
        mapping_version=bundle.mapping_version,
        context_profile_id=bundle.context_profile.profile_id,
        random_tie_break_digest=canonical_sha256(
            {
                "selection_key": request.selection_key,
                "targeted_query_ids": list(targeted_qids),
            }
        ),
    )
    return SelectedBenchmarkBundle(
        source_id=bundle.source_id,
        source_version=bundle.source_version,
        mapping_version=bundle.mapping_version,
        context_profile=bundle.context_profile,
        sampling_algorithm_version=sampling_algorithm_version,
        histories=kept_histories,
        queries=kept_queries,
        diagnostics=diagnostics,
    )


def select_source_bundle(
    bundle: BenchmarkBundle,
    request: SourceSelectionRequest,
    *,
    sampling_algorithm_version: str = SAMPLING_ALGORITHM_VERSION,
) -> SelectedBenchmarkBundle:
    """Apply optional reference pool, targeted selection, or query-first sampling."""
    if request.context_profile_id != bundle.context_profile.profile_id:
        raise SourceRegistryError(
            f"requested context profile {request.context_profile_id!r} does not match "
            f"bundle profile {bundle.context_profile.profile_id!r}"
        )
    histories: Sequence[HistoryCase] = bundle.histories
    queries: Sequence[QueryCase] = bundle.queries
    if "selection_pool" in request.options:
        histories, queries = _apply_selection_pool(
            histories,
            queries,
            request.options["selection_pool"],
            bundle,
            sampling_algorithm_version,
        )
    if "targeted_query_ids" in request.options:
        return _select_targeted_queries(
            histories, queries, request, bundle, sampling_algorithm_version
        )
    meta = SelectionMetadata(
        source_id=bundle.source_id,
        source_version=bundle.source_version,
        mapping_version=bundle.mapping_version,
        context_profile=bundle.context_profile,
        selection_key=request.selection_key,
        sampling_algorithm_version=sampling_algorithm_version,
    )
    return select_query_first(histories, queries, request.family_query_quotas, metadata=meta)


def _validate_sampling_root(
    config: Mapping[str, Any],
    selection_key: str | None,
) -> tuple[Mapping[str, Any], str, tuple[str, ...]]:
    if not isinstance(config, Mapping):
        raise SourceRegistryError("sampling config must be a mapping")
    body = config.get("sampling", config)
    if not isinstance(body, Mapping):
        raise SourceRegistryError("sampling config must be a mapping")
    unknown_fields = set(body) - _ALLOWED_SAMPLING_FIELDS
    if unknown_fields:
        raise SourceRegistryError(f"unknown sampling fields: {sorted(unknown_fields)}")
    selection_kind = body.get("selection_kind")
    if selection_kind is not None and (
        not isinstance(selection_kind, str) or not selection_kind.strip()
    ):
        raise SourceRegistryError("sampling selection_kind must be a non-empty string")
    is_smoke = body.get("is_smoke")
    if is_smoke is not None and not isinstance(is_smoke, bool):
        raise SourceRegistryError("sampling is_smoke must be a boolean")
    raw_targeted = body.get("targeted_query_ids")
    targeted_qids = _normalize_targeted_query_ids(raw_targeted) if raw_targeted is not None else ()
    if selection_kind == "targeted" and not targeted_qids:
        raise SourceRegistryError("targeted sampling requires a non-empty targeted_query_ids list")
    configured_key = body.get("selection_key")
    if configured_key is not None and (not isinstance(configured_key, str) or not configured_key):
        raise SourceRegistryError("sampling selection_key must be a non-empty string")
    if selection_key is not None and configured_key is not None and selection_key != configured_key:
        raise SourceRegistryError("sampling selection_key differs from the configured value")
    effective_key = configured_key or selection_key
    if not effective_key:
        raise SourceRegistryError("sampling selection_key is required")
    return body, effective_key, targeted_qids


def _parse_source_entry(
    source_id: Any,
    raw: Any,
    effective_selection_key: str,
    targeted_qids: tuple[str, ...],
) -> SourceSelectionRequest:
    if not isinstance(source_id, str) or not source_id or not isinstance(raw, Mapping):
        raise SourceRegistryError("sampling sources must map ids to mappings")
    unknown = set(raw) - _ALLOWED_SOURCE_FIELDS
    if unknown:
        raise SourceRegistryError(f"unknown sampling fields for {source_id}: {sorted(unknown)}")
    try:
        context_profile_id = str(raw["context_profile_id"])
        quotas = raw["family_query_quotas"]
    except KeyError as exc:
        raise SourceRegistryError(f"sampling source {source_id} is missing {exc.args[0]}") from exc
    options = raw.get("options", {})
    if not isinstance(options, Mapping):
        raise SourceRegistryError(f"sampling options for {source_id} must be a mapping")
    request_options = dict(options)
    if targeted_qids:
        request_options["targeted_query_ids"] = targeted_qids
    source_key = raw.get("selection_key", f"{effective_selection_key}:{source_id}")
    if not isinstance(source_key, str) or not source_key.strip():
        raise SourceRegistryError(f"sampling selection_key for {source_id} must be non-empty")
    return SourceSelectionRequest(
        context_profile_id=context_profile_id,
        family_query_quotas=dict(quotas),
        selection_key=source_key,
        options=request_options,
    )


def parse_sampling_config(
    config: Mapping[str, Any],
    *,
    selection_key: str | None = None,
) -> dict[str, SourceSelectionRequest]:
    """Parse the nested source/context-profile/family-quota sampling config."""
    body, effective_key, targeted_qids = _validate_sampling_root(config, selection_key)
    sources = body.get("sources")
    if not isinstance(sources, Mapping) or not sources:
        raise SourceRegistryError("sampling.sources must be a non-empty mapping")
    return {
        source_id: _parse_source_entry(source_id, raw, effective_key, targeted_qids)
        for source_id, raw in sources.items()
    }


def materialize_sampling_config(
    config: Mapping[str, Any],
    source_registry: SourceRegistry,
    *,
    selection_key: str | None = None,
) -> dict[str, SelectedBenchmarkBundle]:
    """Parse, materialize, and validate targeted selections for a sampling config."""
    requests = parse_sampling_config(config, selection_key=selection_key)
    selections = {
        source_id: source_registry.create(source_id).materialize(request)
        for source_id, request in sorted(requests.items())
    }
    targeted_qids = extract_targeted_query_ids(config)
    if targeted_qids:
        selections = {
            source_id: bundle for source_id, bundle in selections.items() if bundle.queries
        }
        matched_qids = {
            query.query_id for bundle in selections.values() for query in bundle.queries
        }
        missing = [qid for qid in targeted_qids if qid not in matched_qids]
        if missing:
            raise SourceRegistryError(
                f"targeted query_ids not found in sources: {', '.join(missing)}"
            )
    return selections


class SourceRegistry:
    """Explicit registry mapping source_ids to DatasetSource factory callables."""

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
    "SOURCE_REGISTRY",
    "Capability",
    "DatasetSource",
    "SourceRegistry",
    "SourceRegistryError",
    "SourceSelectionRequest",
    "extract_targeted_query_ids",
    "materialize_sampling_config",
    "parse_sampling_config",
    "select_source_bundle",
]
