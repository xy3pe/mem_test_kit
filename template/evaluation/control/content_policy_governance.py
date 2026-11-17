"""Turn and session impact analysis for content-policy incidents."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from ..contracts.benchmark import HistoryCase, QueryCase, SelectedBenchmarkBundle
from ..contracts.governance import (
    CleanedBenchmarkBundle,
    ContentPolicyAttribution,
    ContentPolicyIncident,
    GovernanceAction,
    GovernanceDecision,
)
from ..contracts.specs import canonical_sha256


class ContentPolicyGovernanceError(ValueError):
    """An incident cannot be mapped to the canonical bundle."""


def _matching_events(history: HistoryCase, incident: ContentPolicyIncident):
    matches = []
    for event in history.events:
        if incident.turn_id and incident.turn_id not in {
            event.turn_id,
            event.event_id,
        }:
            continue
        if incident.session_id and incident.session_id != event.session_id:
            continue
        matches.append(event)
    return tuple(matches)


def _is_dependent(
    query: QueryCase,
    *,
    event_ids: frozenset[str],
    session_ids: frozenset[str],
) -> bool:
    return bool(
        event_ids.intersection(query.evidence_event_ids)
        or session_ids.intersection(query.answer_session_ids)
    )


def _decision_for(
    query_id: str,
    *,
    action: GovernanceAction,
    reason: str,
    incident_id: str,
) -> GovernanceDecision:
    return GovernanceDecision(
        query_id=query_id,
        action=action,
        reason=reason,
        incident_ids=(incident_id,),
    )


def _merge_decisions(
    candidates: Iterable[GovernanceDecision],
) -> tuple[GovernanceDecision, ...]:
    grouped: dict[
        str, tuple[GovernanceAction, list[str], set[str]]
    ] = {}
    for candidate in candidates:
        existing = grouped.get(candidate.query_id)
        if existing is None:
            grouped[candidate.query_id] = (
                candidate.action,
                [candidate.reason],
                set(candidate.incident_ids),
            )
            continue
        action, reasons, incident_ids = existing
        if candidate.action is GovernanceAction.EXCLUDE:
            action = GovernanceAction.EXCLUDE
        if candidate.reason not in reasons:
            reasons.append(candidate.reason)
        incident_ids.update(candidate.incident_ids)
        grouped[candidate.query_id] = (action, reasons, incident_ids)
    return tuple(
        GovernanceDecision(
            query_id=query_id,
            action=action,
            reason="; ".join(sorted(reasons)),
            incident_ids=tuple(sorted(incident_ids)),
        )
        for query_id, (action, reasons, incident_ids) in sorted(grouped.items())
    )


def apply_content_policy_governance(
    bundle: SelectedBenchmarkBundle,
    incidents: Iterable[ContentPolicyIncident],
) -> CleanedBenchmarkBundle:
    """Return a cleaned canonical bundle and a reproducible exclusion manifest."""

    if not isinstance(bundle, SelectedBenchmarkBundle):
        raise ContentPolicyGovernanceError("bundle must be SelectedBenchmarkBundle")
    histories = {history.history_id: history for history in bundle.histories}
    queries_by_history: dict[str, list[QueryCase]] = defaultdict(list)
    for query in bundle.queries:
        queries_by_history[query.history_id].append(query)
    query_ids = {query.query_id for query in bundle.queries}

    removed_turn_ids: set[str] = set()
    decision_candidates: list[GovernanceDecision] = []
    manifest_incidents: list[dict[str, Any]] = []

    for incident in incidents:
        if not isinstance(incident, ContentPolicyIncident):
            raise ContentPolicyGovernanceError(
                "incidents must be ContentPolicyIncident values"
            )
        history = histories.get(incident.history_id)
        if history is None or history.dataset_id != incident.dataset_id:
            raise ContentPolicyGovernanceError(
                f"incident history is not in bundle: {incident.history_id}"
            )
        if incident.attribution is ContentPolicyAttribution.EXACT:
            events = _matching_events(history, incident)
            if not events:
                raise ContentPolicyGovernanceError(
                    f"exact incident turn is not in history: {incident.incident_id}"
                )
            event_ids = frozenset(event.event_id for event in events)
            event_turn_ids = frozenset(event.turn_id for event in events)
            session_ids = frozenset(event.session_id for event in events)
            affected = [
                query
                for query in queries_by_history[history.history_id]
                if _is_dependent(
                    query,
                    event_ids=event_ids,
                    session_ids=session_ids,
                )
            ]
            decision_candidates.extend(
                _decision_for(
                    query.query_id,
                    action=GovernanceAction.EXCLUDE,
                    reason="content_policy_answer_session",
                    incident_id=incident.incident_id,
                )
                for query in affected
            )
            removed_turn_ids.update(event_turn_ids)
            manifest_incidents.append(
                {
                    "incident_id": incident.incident_id,
                    "attribution": incident.attribution.value,
                    "affected_query_ids": sorted(
                        query.query_id for query in affected
                    ),
                    "removed_turn_ids": sorted(event_turn_ids),
                    "action": (
                        "exclude_dependent_queries_and_remove_turn"
                        if affected
                        else "remove_noise_turn"
                    ),
                }
            )
            continue

        requested = set(incident.affected_query_ids)
        if incident.query_id:
            requested.add(incident.query_id)
        if not requested:
            requested = {
                query.query_id
                for query in queries_by_history[history.history_id]
            }
        unknown = requested - query_ids
        if unknown:
            raise ContentPolicyGovernanceError(
                f"incident references unknown queries: {sorted(unknown)}"
            )
        decision_candidates.extend(
            _decision_for(
                query_id,
                action=GovernanceAction.QUARANTINE,
                reason=(
                    "content_policy_context_attribution"
                    if incident.attribution
                    is ContentPolicyAttribution.CONTEXT_CANDIDATES
                    else "content_policy_sample_only_attribution"
                ),
                incident_id=incident.incident_id,
            )
            for query_id in sorted(requested)
        )
        manifest_incidents.append(
            {
                "incident_id": incident.incident_id,
                "attribution": incident.attribution.value,
                "affected_query_ids": sorted(requested),
                "removed_turn_ids": [],
                "action": "quarantine",
            }
        )

    decisions = _merge_decisions(decision_candidates)
    unavailable = {decision.query_id for decision in decisions}
    filtered_queries = tuple(
        query
        for query in bundle.queries
        if query.query_id not in unavailable
    )
    retained_history_ids = {
        query.history_id for query in filtered_queries
    }
    filtered_histories: list[HistoryCase] = []
    for history in bundle.histories:
        if history.history_id not in retained_history_ids:
            continue
        events = tuple(
            event
            for event in history.events
            if event.turn_id not in removed_turn_ids
        )
        if not events:
            continue
        filtered_histories.append(
            HistoryCase(
                history_id=history.history_id,
                dataset_id=history.dataset_id,
                source_version=history.source_version,
                context_profile_id=history.context_profile_id,
                scope_org=history.scope_org,
                scope_user=history.scope_user,
                events=events,
                metadata=history.metadata,
            )
        )

    filtered_bundle = SelectedBenchmarkBundle(
        source_id=bundle.source_id,
        source_version=bundle.source_version,
        mapping_version=bundle.mapping_version,
        context_profile=bundle.context_profile,
        sampling_algorithm_version=bundle.sampling_algorithm_version,
        histories=tuple(filtered_histories),
        queries=filtered_queries,
        diagnostics=bundle.diagnostics,
    )
    before_hash = canonical_sha256(bundle)
    after_hash = canonical_sha256(filtered_bundle)
    manifest = {
        "schema_version": 1,
        "before_bundle_sha256": before_hash,
        "after_bundle_sha256": after_hash,
        "incident_count": len(manifest_incidents),
        "before_history_count": len(bundle.histories),
        "after_history_count": len(filtered_bundle.histories),
        "before_query_count": len(bundle.queries),
        "after_query_count": len(filtered_bundle.queries),
        "excluded_query_ids": sorted(
            decision.query_id
            for decision in decisions
            if decision.action is GovernanceAction.EXCLUDE
        ),
        "quarantined_query_ids": sorted(
            decision.query_id
            for decision in decisions
            if decision.action is GovernanceAction.QUARANTINE
        ),
        "removed_turn_ids": sorted(removed_turn_ids),
        "decisions": [
            {
                "query_id": decision.query_id,
                "action": decision.action.value,
                "reason": decision.reason,
                "incident_ids": list(decision.incident_ids),
            }
            for decision in decisions
        ],
        "incidents": manifest_incidents,
    }
    return CleanedBenchmarkBundle(
        bundle=filtered_bundle,
        decisions=decisions,
        removed_turn_ids=tuple(sorted(removed_turn_ids)),
        before_bundle_sha256=before_hash,
        after_bundle_sha256=after_hash,
        manifest=manifest,
    )


__all__ = [
    "ContentPolicyGovernanceError",
    "apply_content_policy_governance",
]
