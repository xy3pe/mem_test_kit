"""Unit tests for ``mem_eval.engine.content_policy`` governance and incident registry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mem_eval.common.contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from mem_eval.common.contracts.governance import (
    ContentPolicyAttribution,
    ContentPolicyIncident,
    GovernanceAction,
)
from mem_eval.engine.content_policy import (
    ContentPolicyIncidentRegistry,
    apply_content_policy_governance,
)


def _bundle() -> SelectedBenchmarkBundle:
    profile = ContextProfile("full", "full", None)
    history = HistoryCase(
        history_id="history-1",
        dataset_id="dataset-1",
        source_version="v1",
        context_profile_id="full",
        scope_org="eval",
        scope_user="history-1",
        events=(
            HistoryEvent("event-1", "turn-1", "session-1", "user", "answer"),
            HistoryEvent("event-2", "turn-2", "session-2", "user", "other answer"),
            HistoryEvent("event-3", "turn-3", "session-3", "user", "noise"),
        ),
    )
    queries = (
        QueryCase(
            query_id="q1",
            history_id="history-1",
            question="question 1",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single",
            evidence_event_ids=("event-1",),
            answer_session_ids=("session-1",),
        ),
        QueryCase(
            query_id="q2",
            history_id="history-1",
            question="question 2",
            canonical_family=TaskFamily.MULTI_FACT_SYNTHESIS,
            raw_family="multi",
            evidence_event_ids=("event-2",),
            answer_session_ids=("session-2",),
        ),
    )
    diagnostics = SelectionDiagnostics(
        requested_query_count_by_family={
            "single_fact_recall": 1,
            "multi_fact_synthesis": 1,
        },
        eligible_query_count_by_family={
            "single_fact_recall": 1,
            "multi_fact_synthesis": 1,
        },
        actual_query_count_by_family={
            "single_fact_recall": 1,
            "multi_fact_synthesis": 1,
        },
        candidate_history_count_by_family={
            "single_fact_recall": 1,
            "multi_fact_synthesis": 1,
        },
        selected_history_count_by_family={
            "single_fact_recall": 1,
            "multi_fact_synthesis": 1,
        },
        selected_history_count=1,
        history_reuse_count=1,
        sampling_algorithm_version="query-first-balanced-v2",
        mapping_version="map-v1",
        context_profile_id="full",
        random_tie_break_digest="c" * 64,
    )
    return SelectedBenchmarkBundle(
        source_id="source-1",
        source_version="v1",
        mapping_version="map-v1",
        context_profile=profile,
        sampling_algorithm_version="query-first-balanced-v2",
        histories=(history,),
        queries=queries,
        diagnostics=diagnostics,
    )


class ContentPolicyGovernanceTests(unittest.TestCase):
    def test_answer_session_noise_and_quarantine_have_distinct_actions(self) -> None:
        cleaned = apply_content_policy_governance(
            _bundle(),
            (
                ContentPolicyIncident(
                    incident_id="incident-answer",
                    dataset_id="dataset-1",
                    history_id="history-1",
                    stage="extract",
                    attribution=ContentPolicyAttribution.EXACT,
                    session_id="session-1",
                    turn_id="turn-1",
                ),
                ContentPolicyIncident(
                    incident_id="incident-noise",
                    dataset_id="dataset-1",
                    history_id="history-1",
                    stage="extract",
                    attribution=ContentPolicyAttribution.EXACT,
                    session_id="session-3",
                    turn_id="turn-3",
                ),
                ContentPolicyIncident(
                    incident_id="incident-context",
                    dataset_id="dataset-1",
                    history_id="history-1",
                    stage="answer",
                    attribution=ContentPolicyAttribution.CONTEXT_CANDIDATES,
                    affected_query_ids=("q2",),
                ),
            ),
        )

        decisions = {item.query_id: item for item in cleaned.decisions}
        self.assertEqual(decisions["q1"].action, GovernanceAction.EXCLUDE)
        self.assertEqual(decisions["q2"].action, GovernanceAction.QUARANTINE)
        self.assertEqual(cleaned.bundle.queries, ())
        self.assertEqual(cleaned.removed_turn_ids, ("turn-1", "turn-3"))
        self.assertEqual(cleaned.manifest["excluded_query_ids"], ["q1"])
        self.assertEqual(cleaned.manifest["quarantined_query_ids"], ["q2"])
        self.assertNotEqual(
            cleaned.before_bundle_sha256,
            cleaned.after_bundle_sha256,
        )

    def test_noise_only_removes_turn_and_keeps_queries(self) -> None:
        cleaned = apply_content_policy_governance(
            _bundle(),
            (
                ContentPolicyIncident(
                    incident_id="incident-noise",
                    dataset_id="dataset-1",
                    history_id="history-1",
                    stage="extract",
                    attribution=ContentPolicyAttribution.EXACT,
                    session_id="session-3",
                    turn_id="turn-3",
                ),
            ),
        )

        self.assertEqual(cleaned.decisions, ())
        self.assertEqual(
            {item.query_id for item in cleaned.bundle.queries},
            {"q1", "q2"},
        )
        self.assertEqual(len(cleaned.bundle.histories[0].events), 2)
        self.assertEqual(cleaned.removed_turn_ids, ("turn-3",))

    def test_registry_round_trips_and_deduplicates_incidents(self) -> None:
        incident = ContentPolicyIncident(
            incident_id="incident-1",
            dataset_id="dataset-1",
            history_id="history-1",
            stage="extract",
            attribution=ContentPolicyAttribution.EXACT,
            session_id="session-1",
            turn_id="turn-1",
            affected_query_ids=("q1",),
        )
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentPolicyIncidentRegistry(Path(directory) / "incidents.jsonl")
            registry.append(incident)
            registry.append(incident)

            self.assertEqual(registry.load(), (incident,))
            self.assertEqual(registry.path.stat().st_mode & 0o777, 0o600)
            conflicting = ContentPolicyIncident(
                incident_id="incident-1",
                dataset_id="dataset-1",
                history_id="history-1",
                stage="extract",
                attribution=ContentPolicyAttribution.EXACT,
                session_id="session-2",
                turn_id="turn-2",
            )
            with self.assertRaises(ValueError):
                registry.append(conflicting)


if __name__ == "__main__":
    unittest.main()
