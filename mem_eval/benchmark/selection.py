"""Deterministic query-first family quota selection."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mem_eval.common.contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.hashing import sha256_bytes

SAMPLING_ALGORITHM_VERSION = "query-first-balanced-v2"


class SelectionError(ValueError):
    """Base error for query-first selection."""


class SelectionCapacityError(SelectionError):
    """Requested family quota exceeds eligible query capacity."""


@dataclass(frozen=True)
class SelectionMetadata:
    """Source identity and tie-breaking seed for ``select_query_first``."""

    source_id: str
    source_version: str
    mapping_version: str
    context_profile: ContextProfile
    selection_key: str
    sampling_algorithm_version: str = SAMPLING_ALGORITHM_VERSION


@dataclass
class _SelectionState:
    selection_key: str
    queries_by_family: Mapping[TaskFamily, list[QueryCase]]
    selected_query_ids: set[str]
    selected_history_ids: set[str]
    selected_by_history_family: Counter[tuple[str, TaskFamily]]
    actual_counts: dict[str, int]


def selection_fingerprint(
    bundle: SelectedBenchmarkBundle,
    method_fingerprint: str,
) -> str:
    """Bind source selection and context profile to an existing method fingerprint."""
    if (
        not isinstance(method_fingerprint, str)
        or len(method_fingerprint) != 64
        or method_fingerprint.lower() != method_fingerprint
    ):
        raise SelectionError("method_fingerprint must be a lowercase SHA-256")
    return canonical_sha256(
        {
            "schema_version": 1,
            "method_fingerprint": method_fingerprint,
            "source_id": bundle.source_id,
            "source_version": bundle.source_version,
            "mapping_version": bundle.mapping_version,
            "context_profile": bundle.context_profile,
            "sampling_algorithm_version": bundle.sampling_algorithm_version,
            "histories": bundle.histories,
            "queries": bundle.queries,
        }
    )


def _stable_rank(seed: str, namespace: str, value: str) -> str:
    return sha256_bytes(f"{seed}\0{namespace}\0{value}".encode())


def _balanced_history_allocations(
    history_ids: Sequence[str],
    capacities: Mapping[str, int],
    total: int,
) -> dict[str, int]:
    """Spread a family quota across its selected contexts by round-robin."""
    if total < 0 or total > sum(capacities[history_id] for history_id in history_ids):
        raise SelectionError("balanced allocation exceeds selected history capacity")
    allocations = {history_id: 0 for history_id in history_ids}
    assigned = 0
    while assigned < total:
        for history_id in history_ids:
            if allocations[history_id] >= capacities[history_id]:
                continue
            allocations[history_id] += 1
            assigned += 1
            if assigned == total:
                break
    return allocations


def _normalized_quotas(quotas: Mapping[str, int]) -> dict[TaskFamily, int]:
    if not isinstance(quotas, Mapping) or not quotas:
        raise SelectionError("family_query_quotas must be a non-empty mapping")
    normalized: dict[TaskFamily, int] = {}
    for raw_family, quota in quotas.items():
        try:
            family = (
                raw_family if isinstance(raw_family, TaskFamily) else TaskFamily(str(raw_family))
            )
        except ValueError as exc:
            raise SelectionError(f"unknown task family: {raw_family}") from exc
        if not isinstance(quota, int) or isinstance(quota, bool) or quota <= 0:
            raise SelectionError(f"quota for {family.value} must be a positive integer")
        if family in normalized:
            raise SelectionError(f"duplicate quota for {family.value}")
        normalized[family] = quota
    return normalized


def _validate_inputs(
    histories: Sequence[HistoryCase],
    queries: Sequence[QueryCase],
    context_profile: ContextProfile,
) -> dict[str, HistoryCase]:
    history_by_id = {history.history_id: history for history in histories}
    if len(history_by_id) != len(histories):
        raise SelectionError("history ids must be unique")
    query_ids = [query.query_id for query in queries]
    if len(query_ids) != len(set(query_ids)):
        raise SelectionError("query ids must be unique")
    if any(query.history_id not in history_by_id for query in queries):
        raise SelectionError("query references an unknown history")
    if any(history.context_profile_id != context_profile.profile_id for history in histories):
        raise SelectionError("history context profile differs from selection profile")
    return history_by_id


def _other_family_overlap(
    history_id: str,
    other_families: set[TaskFamily],
    state: _SelectionState,
) -> tuple[int, int]:
    other_family_count = 0
    other_query_count = 0
    for other in other_families:
        count = sum(
            1
            for query in state.queries_by_family.get(other, ())
            if query.history_id == history_id and query.query_id not in state.selected_query_ids
        )
        if count:
            other_family_count += 1
            other_query_count += count
    return other_family_count, other_query_count


def _choose_histories(
    family: TaskFamily,
    by_history: Mapping[str, list[QueryCase]],
    remaining: int,
    outstanding: set[TaskFamily],
    state: _SelectionState,
) -> list[str]:
    chosen: list[str] = []
    available_capacity = 0
    other_families = outstanding - {family}
    while available_capacity < remaining:
        candidates: list[tuple[tuple[object, ...], str]] = []
        for history_id, items in by_history.items():
            if history_id in chosen:
                continue
            other_family_count, other_query_count = _other_family_overlap(
                history_id, other_families, state
            )
            rank = _stable_rank(state.selection_key, family.value, history_id)
            score = (
                0 if history_id in state.selected_history_ids else 1,
                -len(items),
                -other_family_count,
                -other_query_count,
                rank,
            )
            candidates.append((score, history_id))
        if not candidates:
            raise SelectionCapacityError(f"cannot fill quota for {family.value}")
        _, chosen_history_id = min(candidates, key=lambda item: item[0])
        chosen.append(chosen_history_id)
        available_capacity += len(by_history[chosen_history_id])
    return chosen


def _fill_family_quota(
    family: TaskFamily,
    quota: int,
    outstanding: set[TaskFamily],
    state: _SelectionState,
) -> None:
    remaining = quota - state.actual_counts[family.value]
    family_queries = state.queries_by_family.get(family, [])
    if remaining > len(family_queries):
        raise SelectionCapacityError(f"quota for {family.value} exceeds eligible query capacity")
    by_history: dict[str, list[QueryCase]] = defaultdict(list)
    for query in family_queries:
        if query.query_id not in state.selected_query_ids:
            by_history[query.history_id].append(query)
    if not by_history:
        raise SelectionCapacityError(f"cannot fill quota for {family.value}")

    chosen_histories = _choose_histories(family, by_history, remaining, outstanding, state)
    allocations = _balanced_history_allocations(
        chosen_histories,
        {history_id: len(by_history[history_id]) for history_id in chosen_histories},
        remaining,
    )
    for chosen_history_id in chosen_histories:
        ordered = sorted(
            by_history[chosen_history_id],
            key=lambda query: _stable_rank(state.selection_key, family.value, query.query_id),
        )
        take = ordered[: allocations[chosen_history_id]]
        for query in take:
            state.selected_query_ids.add(query.query_id)
        state.actual_counts[family.value] += len(take)
        state.selected_history_ids.add(chosen_history_id)
        state.selected_by_history_family[(chosen_history_id, family)] += len(take)


def _resolve_metadata(
    metadata: SelectionMetadata | None, kwargs: dict[str, Any]
) -> SelectionMetadata:
    if metadata is not None:
        if kwargs:
            raise SelectionError(
                f"unexpected keyword arguments alongside metadata: {sorted(kwargs)}"
            )
        return metadata
    try:
        return SelectionMetadata(
            source_id=kwargs.pop("source_id"),
            source_version=kwargs.pop("source_version"),
            mapping_version=kwargs.pop("mapping_version"),
            context_profile=kwargs.pop("context_profile"),
            selection_key=kwargs.pop("selection_key"),
            sampling_algorithm_version=kwargs.pop(
                "sampling_algorithm_version", SAMPLING_ALGORITHM_VERSION
            ),
        )
    except KeyError as exc:
        raise SelectionError(f"missing selection metadata field: {exc.args[0]}") from exc


def select_query_first(
    histories: Sequence[HistoryCase],
    queries: Sequence[QueryCase],
    family_query_quotas: Mapping[str, int],
    metadata: SelectionMetadata | None = None,
    **kwargs: Any,
) -> SelectedBenchmarkBundle:
    """Select family-sized query quotas while reusing histories greedily."""
    meta = _resolve_metadata(metadata, kwargs)
    if kwargs:
        raise SelectionError(f"unexpected selection keyword arguments: {sorted(kwargs)}")
    if not meta.selection_key:
        raise SelectionError("selection_key must be non-empty")

    quotas = _normalized_quotas(family_query_quotas)
    history_by_id = _validate_inputs(histories, queries, meta.context_profile)

    queries_by_family: dict[TaskFamily, list[QueryCase]] = defaultdict(list)
    for query in sorted(queries, key=lambda item: item.query_id):
        queries_by_family[query.canonical_family].append(query)

    eligible_counts = {family.value: len(queries_by_family.get(family, ())) for family in quotas}
    capacity_failures = tuple(
        family.value for family, quota in quotas.items() if eligible_counts[family.value] < quota
    )
    if capacity_failures:
        raise SelectionCapacityError(
            "family quota exceeds eligible query capacity: " + ", ".join(capacity_failures)
        )

    candidate_histories = {
        family: {query.history_id for query in queries_by_family.get(family, ())}
        for family in quotas
    }
    family_order = sorted(
        quotas,
        key=lambda family: (len(candidate_histories[family]), -quotas[family], family.value),
    )

    state = _SelectionState(
        selection_key=meta.selection_key,
        queries_by_family=queries_by_family,
        selected_query_ids=set(),
        selected_history_ids=set(),
        selected_by_history_family=Counter(),
        actual_counts={family.value: 0 for family in quotas},
    )
    for family in family_order:
        outstanding = {
            item for item in family_order if quotas[item] > state.actual_counts[item.value]
        }
        _fill_family_quota(family, quotas[family], outstanding, state)

    selected_queries = tuple(
        query for query in queries if query.query_id in state.selected_query_ids
    )
    selected_histories = tuple(history_by_id[hid] for hid in sorted(state.selected_history_ids))
    families_per_history: Counter[str] = Counter()
    for history_id, _family in state.selected_by_history_family:
        families_per_history[history_id] += 1

    diagnostics = SelectionDiagnostics(
        requested_query_count_by_family={family.value: quotas[family] for family in quotas},
        eligible_query_count_by_family=eligible_counts,
        actual_query_count_by_family=state.actual_counts,
        candidate_history_count_by_family={
            family.value: len(candidate_histories[family]) for family in quotas
        },
        selected_history_count_by_family={
            family.value: len(
                {q.history_id for q in selected_queries if q.canonical_family == family}
            )
            for family in quotas
        },
        selected_history_count=len(selected_histories),
        history_reuse_count=sum(1 for count in families_per_history.values() if count > 1),
        sampling_algorithm_version=meta.sampling_algorithm_version,
        mapping_version=meta.mapping_version,
        context_profile_id=meta.context_profile.profile_id,
        random_tie_break_digest=canonical_sha256(
            {
                "selection_key": meta.selection_key,
                "algorithm": meta.sampling_algorithm_version,
                "family_order": [family.value for family in family_order],
                "history_ranks": {
                    history_id: _stable_rank(meta.selection_key, family.value, history_id)
                    for family in family_order
                    for history_id in candidate_histories[family]
                },
            }
        ),
    )
    return SelectedBenchmarkBundle(
        source_id=meta.source_id,
        source_version=meta.source_version,
        mapping_version=meta.mapping_version,
        context_profile=meta.context_profile,
        sampling_algorithm_version=meta.sampling_algorithm_version,
        histories=selected_histories,
        queries=selected_queries,
        diagnostics=diagnostics,
    )


__all__ = [
    "SAMPLING_ALGORITHM_VERSION",
    "SelectionCapacityError",
    "SelectionError",
    "SelectionMetadata",
    "select_query_first",
    "selection_fingerprint",
]
