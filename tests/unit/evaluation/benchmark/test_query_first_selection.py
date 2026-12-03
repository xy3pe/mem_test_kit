import unittest
from collections import Counter

from template.evaluation.benchmark.selection import (
    SelectionCapacityError,
    select_query_first,
)
from template.evaluation.benchmark.source import SourceSelectionRequest, select_source_bundle
from template.evaluation.contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from template.evaluation.contracts.specs import canonical_sha256


PROFILE = ContextProfile("full", "full", None)


def history(history_id):
    return HistoryCase(
        history_id=history_id,
        dataset_id="fixture",
        source_version="v1",
        context_profile_id="full",
        scope_org="fixture",
        scope_user=history_id,
        events=(
            HistoryEvent(
                event_id=f"{history_id}:e1",
                turn_id="1",
                session_id="s1",
                role="user",
                content="fixture",
            ),
        ),
    )


def query(query_id, history_id, family):
    return QueryCase(
        query_id=query_id,
        history_id=history_id,
        question=query_id,
        canonical_family=family,
        raw_family=family.value,
    )


class QueryFirstSelectionTests(unittest.TestCase):
    def setUp(self):
        self.histories = (history("h1"), history("h2"))
        self.queries = (
            query("a1", "h1", TaskFamily.SINGLE_FACT_RECALL),
            query("t1", "h1", TaskFamily.TEMPORAL_REASONING),
            query("a3", "h2", TaskFamily.SINGLE_FACT_RECALL),
            query("t2", "h2", TaskFamily.TEMPORAL_REASONING),
            query("t3", "h2", TaskFamily.TEMPORAL_REASONING),
        )

    def _select(self):
        return select_query_first(
            self.histories,
            self.queries,
            {"single_fact_recall": 1, "temporal_reasoning": 2},
            source_id="fixture",
            source_version="v1",
            mapping_version="map-v1",
            context_profile=PROFILE,
            selection_key="campaign-1",
        )

    def test_history_affinity_deduplicates_history(self):
        bundle = self._select()
        self.assertEqual({item.history_id for item in bundle.histories}, {"h2"})
        self.assertEqual({item.query_id for item in bundle.queries}, {"a3", "t2", "t3"})
        self.assertEqual(bundle.diagnostics.history_reuse_count, 1)

    def test_subset_cannot_draw_outside_the_named_reference_pool(self):
        raw = BenchmarkBundle("fixture", "v1", "map-v1", PROFILE, self.histories, self.queries)
        pool = {"selection_key": "campaign-1", "family_query_quotas": {"single_fact_recall": 1, "temporal_reasoning": 2}}
        req = SourceSelectionRequest("full", {"single_fact_recall": 1}, "subset", {"selection_pool": pool})
        self.assertEqual([q.query_id for q in select_source_bundle(raw, req).queries], ["a3"])
        too_many = SourceSelectionRequest("full", {"single_fact_recall": 2}, "subset", {"selection_pool": pool})
        with self.assertRaises(SelectionCapacityError):
            select_source_bundle(raw, too_many)

    def test_selection_is_deterministic(self):
        first = self._select()
        second = self._select()
        self.assertEqual(canonical_sha256(first), canonical_sha256(second))

    def test_family_quota_is_balanced_across_selected_histories(self):
        histories = (history("h1"), history("h2"))
        queries = tuple(
            query(f"h1:{index}", "h1", TaskFamily.SINGLE_FACT_RECALL)
            for index in range(19)
        ) + tuple(
            query(f"h2:{index}", "h2", TaskFamily.SINGLE_FACT_RECALL)
            for index in range(15)
        )
        bundle = select_query_first(
            histories,
            queries,
            {"single_fact_recall": 20},
            source_id="fixture",
            source_version="v1",
            mapping_version="map-v1",
            context_profile=PROFILE,
            selection_key="campaign-1",
        )
        counts = Counter(item.history_id for item in bundle.queries)
        self.assertEqual(counts, Counter({"h1": 10, "h2": 10}))
        self.assertEqual(
            bundle.diagnostics.selected_history_count_by_family,
            {"single_fact_recall": 2},
        )
        self.assertEqual(bundle.sampling_algorithm_version, "query-first-balanced-v2")

    def test_capacity_failure_is_explicit(self):
        with self.assertRaises(SelectionCapacityError):
            select_query_first(
                self.histories,
                self.queries,
                {"single_fact_recall": 3},
                source_id="fixture",
                source_version="v1",
                mapping_version="map-v1",
                context_profile=PROFILE,
                selection_key="campaign-1",
            )


if __name__ == "__main__":
    unittest.main()
