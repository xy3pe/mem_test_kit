"""Deterministic query-first family quota selection."""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence

from ..contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from ..contracts.specs import canonical_sha256


SAMPLING_ALGORITHM_VERSION = "query-first-balanced-v2"


class SelectionError(ValueError):
    """Base error for query-first selection."""


class SelectionCapacityError(SelectionError):
    """Requested family quota exceeds eligible query capacity."""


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
    return hashlib.sha256(f"{seed}\0{namespace}\0{value}".encode("utf-8")).hexdigest()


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
                raw_family
                if isinstance(raw_family, TaskFamily)
                else TaskFamily(str(raw_family))
            )
        except ValueError as exc:
            raise SelectionError(f"unknown task family: {raw_family}") from exc
        if not isinstance(quota, int) or isinstance(quota, bool) or quota <= 0:
            raise SelectionError(f"quota for {family.value} must be a positive integer")
        if family in normalized:
            raise SelectionError(f"duplicate quota for {family.value}")
        normalized[family] = quota
    return normalized


def select_query_first(
    histories: Sequence[HistoryCase],
    queries: Sequence[QueryCase],
    family_query_quotas: Mapping[str, int],
    *,
    source_id: str,
    source_version: str,
    mapping_version: str,
    context_profile: ContextProfile,
    selection_key: str,
    sampling_algorithm_version: str = SAMPLING_ALGORITHM_VERSION,
) -> SelectedBenchmarkBundle:
    """Select family-sized query quotas while reusing histories greedily."""

    if not selection_key:
        raise SelectionError("selection_key must be non-empty")
    quotas = _normalized_quotas(family_query_quotas)
    history_by_id = {history.history_id: history for history in histories}
    if len(history_by_id) != len(histories):
        raise SelectionError("history ids must be unique")
    query_ids = [query.query_id for query in queries]
    if len(query_ids) != len(set(query_ids)):
        raise SelectionError("query ids must be unique")
    if any(query.history_id not in history_by_id for query in queries):
        raise SelectionError("query references an unknown history")
    if any(
        history.context_profile_id != context_profile.profile_id
        for history in histories
    ):
        raise SelectionError("history context profile differs from selection profile")

    queries_by_family: dict[TaskFamily, list[QueryCase]] = defaultdict(list)
    for query in sorted(queries, key=lambda item: item.query_id):
        queries_by_family[query.canonical_family].append(query)

    eligible_counts = {
        family.value: len(queries_by_family.get(family, ())) for family in quotas
    }
    capacity_failures = tuple(
        family.value
        for family, quota in quotas.items()
        if eligible_counts[family.value] < quota
    )
    if capacity_failures:
        raise SelectionCapacityError(
            "family quota exceeds eligible query capacity: "
            + ", ".join(capacity_failures)
        )

    candidate_histories = {
        family: {
            query.history_id for query in queries_by_family.get(family, ())
        }
        for family in quotas
    }
    family_order = sorted(
        quotas,
        key=lambda family: (
            len(candidate_histories[family]),
            -quotas[family],
            family.value,
        ),
    )

    selected_query_ids: set[str] = set()
    selected_history_ids: set[str] = set()
    selected_by_history_family: Counter[tuple[str, TaskFamily]] = Counter()
    requested_counts = {family.value: quotas[family] for family in quotas}
    actual_counts = {family.value: 0 for family in quotas}

    def remaining_for(family: TaskFamily) -> int:
        return quotas[family] - actual_counts[family.value]

    for family in family_order:
        remaining = remaining_for(family)
        family_queries = queries_by_family.get(family, [])
        if remaining > len(family_queries):
            raise SelectionCapacityError(
                f"quota for {family.value} exceeds eligible query capacity"
            )
        by_history: dict[str, list[QueryCase]] = defaultdict(list)
        for query in family_queries:
            if query.query_id not in selected_query_ids:
                by_history[query.history_id].append(query)
        if not by_history:
            raise SelectionCapacityError(f"cannot fill quota for {family.value}")

        outstanding = {item for item in family_order if remaining_for(item) > 0}
        chosen_histories: list[str] = []
        available_capacity = 0
        while available_capacity < remaining:
            candidates: list[tuple[tuple[object, ...], str]] = []
            for history_id, items in by_history.items():
                if history_id in chosen_histories:
                    continue
                other_family_count = 0
                other_query_count = 0
                for other in outstanding - {family}:
                    count = sum(
                        1
                        for query in queries_by_family.get(other, ())
                        if query.history_id == history_id
                        and query.query_id not in selected_query_ids
                    )
                    if count:
                        other_family_count += 1
                        other_query_count += count
                rank = _stable_rank(selection_key, family.value, history_id)
                candidates.append(
                    (
                        (
                            0 if history_id in selected_history_ids else 1,
                            -len(items),
                            -other_family_count,
                            -other_query_count,
                            rank,
                        ),
                        history_id,
                    )
                )
            if not candidates:
                raise SelectionCapacityError(f"cannot fill quota for {family.value}")
            _, chosen_history_id = min(candidates, key=lambda item: item[0])
            chosen_histories.append(chosen_history_id)
            available_capacity += len(by_history[chosen_history_id])

        allocations = _balanced_history_allocations(
            chosen_histories,
            {history_id: len(by_history[history_id]) for history_id in chosen_histories},
            remaining,
        )
        for chosen_history_id in chosen_histories:
            chosen_queries = sorted(
                by_history[chosen_history_id],
                key=lambda query: _stable_rank(
                    selection_key, family.value, query.query_id
                ),
            )
            take = chosen_queries[: allocations[chosen_history_id]]
            for query in take:
                selected_query_ids.add(query.query_id)
            actual_counts[family.value] += len(take)
            selected_history_ids.add(chosen_history_id)
            selected_by_history_family[(chosen_history_id, family)] += len(take)

    selected_queries = tuple(
        query for query in queries if query.query_id in selected_query_ids
    )
    selected_histories = tuple(
        history_by_id[history_id]
        for history_id in sorted(selected_history_ids)
    )
    selected_history_count_by_family = {
        family.value: len(
            {
                query.history_id
                for query in selected_queries
                if query.canonical_family == family
            }
        )
        for family in quotas
    }
    families_per_history: Counter[str] = Counter()
    for history_id, _family in selected_by_history_family:
        families_per_history[history_id] += 1
    reuse_count = sum(1 for count in families_per_history.values() if count > 1)
    tie_digest = canonical_sha256(
        {
            "selection_key": selection_key,
            "algorithm": sampling_algorithm_version,
            "family_order": [family.value for family in family_order],
            "history_ranks": {
                history_id: _stable_rank(selection_key, family.value, history_id)
                for family in family_order
                for history_id in candidate_histories[family]
            },
        }
    )
    diagnostics = SelectionDiagnostics(
        requested_query_count_by_family=requested_counts,
        eligible_query_count_by_family=eligible_counts,
        actual_query_count_by_family=actual_counts,
        candidate_history_count_by_family={
            family.value: len(candidate_histories[family]) for family in quotas
        },
        selected_history_count_by_family=selected_history_count_by_family,
        selected_history_count=len(selected_histories),
        history_reuse_count=reuse_count,
        sampling_algorithm_version=sampling_algorithm_version,
        mapping_version=mapping_version,
        context_profile_id=context_profile.profile_id,
        random_tie_break_digest=tie_digest,
    )
    return SelectedBenchmarkBundle(
        source_id=source_id,
        source_version=source_version,
        mapping_version=mapping_version,
        context_profile=context_profile,
        sampling_algorithm_version=sampling_algorithm_version,
        histories=selected_histories,
        queries=selected_queries,
        diagnostics=diagnostics,
    )


__all__ = [
    "SAMPLING_ALGORITHM_VERSION",
    "SelectionCapacityError",
    "SelectionError",
    "selection_fingerprint",
    "select_query_first",
]
