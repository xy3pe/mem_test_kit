"""Content-policy impact analysis and append-only canonical incident registry."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.benchmark import (
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
)
from mem_eval.common.contracts.governance import (
    CleanedBenchmarkBundle,
    ContentPolicyAttribution,
    ContentPolicyIncident,
    GovernanceAction,
    GovernanceDecision,
)
from mem_eval.common.contracts.specs import canonical_sha256


class ContentPolicyGovernanceError(ValueError):
    """An incident cannot be mapped to the canonical bundle."""


def _matching_events(
    history: HistoryCase,
    incident: ContentPolicyIncident,
) -> tuple[HistoryEvent, ...]:
    matches: list[HistoryEvent] = []
    for event in history.events:
        if incident.turn_id and incident.turn_id not in {event.turn_id, event.event_id}:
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
    grouped: dict[str, tuple[GovernanceAction, list[str], set[str]]] = {}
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


def _apply_exact_incident(
    incident: ContentPolicyIncident,
    history: HistoryCase,
    history_queries: list[QueryCase],
) -> tuple[list[GovernanceDecision], frozenset[str], dict[str, Any]]:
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
        for query in history_queries
        if _is_dependent(query, event_ids=event_ids, session_ids=session_ids)
    ]
    decisions = [
        _decision_for(
            query.query_id,
            action=GovernanceAction.EXCLUDE,
            reason="content_policy_answer_session",
            incident_id=incident.incident_id,
        )
        for query in affected
    ]
    action_name = "exclude_dependent_queries_and_remove_turn" if affected else "remove_noise_turn"
    entry = {
        "incident_id": incident.incident_id,
        "attribution": incident.attribution.value,
        "affected_query_ids": sorted(query.query_id for query in affected),
        "removed_turn_ids": sorted(event_turn_ids),
        "action": action_name,
    }
    return decisions, event_turn_ids, entry


def _apply_quarantine_incident(
    incident: ContentPolicyIncident,
    history_queries: list[QueryCase],
    known_query_ids: set[str],
) -> tuple[list[GovernanceDecision], dict[str, Any]]:
    requested = set(incident.affected_query_ids)
    if incident.query_id:
        requested.add(incident.query_id)
    if not requested:
        requested = {query.query_id for query in history_queries}
    unknown = requested - known_query_ids
    if unknown:
        raise ContentPolicyGovernanceError(
            f"incident references unknown queries: {sorted(unknown)}"
        )
    reason = (
        "content_policy_context_attribution"
        if incident.attribution is ContentPolicyAttribution.CONTEXT_CANDIDATES
        else "content_policy_sample_only_attribution"
    )
    decisions = [
        _decision_for(
            query_id,
            action=GovernanceAction.QUARANTINE,
            reason=reason,
            incident_id=incident.incident_id,
        )
        for query_id in sorted(requested)
    ]
    entry = {
        "incident_id": incident.incident_id,
        "attribution": incident.attribution.value,
        "affected_query_ids": sorted(requested),
        "removed_turn_ids": [],
        "action": "quarantine",
    }
    return decisions, entry


def _build_filtered_bundle(
    bundle: SelectedBenchmarkBundle,
    unavailable_query_ids: set[str],
    removed_turn_ids: set[str],
) -> SelectedBenchmarkBundle:
    filtered_queries = tuple(
        query for query in bundle.queries if query.query_id not in unavailable_query_ids
    )
    retained_history_ids = {query.history_id for query in filtered_queries}
    filtered_histories: list[HistoryCase] = []
    for history in bundle.histories:
        if history.history_id not in retained_history_ids:
            continue
        events = tuple(event for event in history.events if event.turn_id not in removed_turn_ids)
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
    return SelectedBenchmarkBundle(
        source_id=bundle.source_id,
        source_version=bundle.source_version,
        mapping_version=bundle.mapping_version,
        context_profile=bundle.context_profile,
        sampling_algorithm_version=bundle.sampling_algorithm_version,
        histories=tuple(filtered_histories),
        queries=filtered_queries,
        diagnostics=bundle.diagnostics,
    )


def _build_manifest(
    bundle: SelectedBenchmarkBundle,
    filtered_bundle: SelectedBenchmarkBundle,
    decisions: tuple[GovernanceDecision, ...],
    removed_turn_ids: tuple[str, ...],
    manifest_incidents: list[dict[str, Any]],
) -> tuple[str, str, dict[str, Any]]:
    before_hash = canonical_sha256(bundle)
    after_hash = canonical_sha256(filtered_bundle)
    excluded_ids = sorted(
        decision.query_id for decision in decisions if decision.action is GovernanceAction.EXCLUDE
    )
    quarantined_ids = sorted(
        decision.query_id
        for decision in decisions
        if decision.action is GovernanceAction.QUARANTINE
    )
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "before_bundle_sha256": before_hash,
        "after_bundle_sha256": after_hash,
        "incident_count": len(manifest_incidents),
        "before_history_count": len(bundle.histories),
        "after_history_count": len(filtered_bundle.histories),
        "before_query_count": len(bundle.queries),
        "after_query_count": len(filtered_bundle.queries),
        "excluded_query_ids": excluded_ids,
        "quarantined_query_ids": quarantined_ids,
        "removed_turn_ids": list(removed_turn_ids),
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
    return before_hash, after_hash, manifest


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
            raise ContentPolicyGovernanceError("incidents must be ContentPolicyIncident values")
        history = histories.get(incident.history_id)
        if history is None or history.dataset_id != incident.dataset_id:
            raise ContentPolicyGovernanceError(
                f"incident history is not in bundle: {incident.history_id}"
            )
        history_queries = queries_by_history[history.history_id]
        if incident.attribution is ContentPolicyAttribution.EXACT:
            new_decisions, new_turns, entry = _apply_exact_incident(
                incident, history, history_queries
            )
            decision_candidates.extend(new_decisions)
            removed_turn_ids.update(new_turns)
            manifest_incidents.append(entry)
            continue
        new_decisions, entry = _apply_quarantine_incident(incident, history_queries, query_ids)
        decision_candidates.extend(new_decisions)
        manifest_incidents.append(entry)

    decisions = _merge_decisions(decision_candidates)
    unavailable = {decision.query_id for decision in decisions}
    filtered_bundle = _build_filtered_bundle(bundle, unavailable, removed_turn_ids)
    sorted_removed = tuple(sorted(removed_turn_ids))
    before_hash, after_hash, manifest = _build_manifest(
        bundle, filtered_bundle, decisions, sorted_removed, manifest_incidents
    )
    return CleanedBenchmarkBundle(
        bundle=filtered_bundle,
        decisions=decisions,
        removed_turn_ids=sorted_removed,
        before_bundle_sha256=before_hash,
        after_bundle_sha256=after_hash,
        manifest=manifest,
    )


def _decode_incident_row(raw: Mapping[str, Any]) -> ContentPolicyIncident:
    return ContentPolicyIncident(
        incident_id=str(raw["incident_id"]),
        dataset_id=str(raw["dataset_id"]),
        history_id=str(raw["history_id"]),
        stage=str(raw["stage"]),
        attribution=ContentPolicyAttribution(raw["attribution"]),
        session_id=str(raw.get("session_id", "")),
        turn_id=str(raw.get("turn_id", "")),
        query_id=str(raw.get("query_id", "")),
        affected_query_ids=tuple(raw.get("affected_query_ids", ())),
        reason=str(raw.get("reason", "")),
    )


class ContentPolicyIncidentRegistry:
    """Append-only JSONL registry of deduplicated content-policy incidents."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, incident: ContentPolicyIncident) -> None:
        """Append ``incident`` idempotently; raise on conflicting duplicate ID."""
        if not isinstance(incident, ContentPolicyIncident):
            raise ValueError("registry only accepts ContentPolicyIncident values")
        rows = tuple(self.load()) if self.path.exists() else ()
        for existing in rows:
            if existing.incident_id != incident.incident_id:
                continue
            if existing != incident:
                raise ValueError(f"conflicting content-policy incident: {incident.incident_id}")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(incident)
        payload["attribution"] = incident.attribution.value
        payload["affected_query_ids"] = list(incident.affected_query_ids)
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        descriptor = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(descriptor, line)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def load(self) -> tuple[ContentPolicyIncident, ...]:
        """Load and validate all incidents from the JSONL registry."""
        if not self.path.is_file():
            return ()
        incidents: list[ContentPolicyIncident] = []
        seen: set[str] = set()
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                    incident = _decode_incident_row(raw)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"invalid content-policy registry row {line_number}: {exc}"
                    ) from exc
                if incident.incident_id in seen:
                    raise ValueError(f"duplicate content-policy incident: {incident.incident_id}")
                seen.add(incident.incident_id)
                incidents.append(incident)
        return tuple(incidents)

    def __iter__(self) -> Iterator[ContentPolicyIncident]:
        return iter(self.load())


__all__ = [
    "ContentPolicyGovernanceError",
    "ContentPolicyIncidentRegistry",
    "apply_content_policy_governance",
]
