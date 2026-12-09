import unittest
from collections import Counter

from template.evaluation.benchmark.selection import (
    SelectionCapacityError,
    select_query_first,
)
from template.evaluation.benchmark.source import (
    Capability,
    SourceRegistry,
    SourceRegistryError,
    SourceSelectionRequest,
    materialize_sampling_config,
    select_source_bundle,
)
from template.evaluation.control.canonical_launcher import (
    materialize_daily_selection,
    query_manifest_sha256,
    selection_digest,
)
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

    def test_targeted_selection_materializes_and_validates_frozen_manifest(self):
        raw_primary = BenchmarkBundle(
            "fixture", "v1", "map-v1", PROFILE, self.histories, self.queries
        )
        raw_other = BenchmarkBundle(
            "other",
            "v1",
            "map-v1",
            PROFILE,
            (history("h_other"),),
            (query("other_q1", "h_other", TaskFamily.SINGLE_FACT_RECALL),),
        )

        class _BundleSource:
            def __init__(self, bundle):
                self._bundle = bundle
                self.source_id = bundle.source_id
                self.source_version = bundle.source_version

            def capabilities(self):
                return Capability(
                    self.source_id,
                    frozenset({TaskFamily.SINGLE_FACT_RECALL, TaskFamily.TEMPORAL_REASONING}),
                    frozenset({"text"}),
                    frozenset({"open_qa.v1"}),
                    {"full": PROFILE},
                )

            def default_task_bindings(self):
                return {TaskFamily.SINGLE_FACT_RECALL: "open_qa.v1"}

            def materialize(self, request):
                return select_source_bundle(self._bundle, request)

        registry = SourceRegistry()
        registry.register("fixture", lambda: _BundleSource(raw_primary))
        registry.register("other", lambda: _BundleSource(raw_other))

        # a1 is NOT chosen by query-first selection (which picks h2: a3, t2, t3),
        # yet targeted selection must locate a1 directly from the raw bundle and drop 'other'.
        cfg = {
            "sampling": {
                "selection_key": "targeted-deadbeef12345678",
                "selection_kind": "targeted",
                "is_smoke": True,
                "targeted_query_ids": ["a1"],
                "sources": {
                    "fixture": {
                        "context_profile_id": "full",
                        "family_query_quotas": {"single_fact_recall": 1, "temporal_reasoning": 2},
                    },
                    "other": {
                        "context_profile_id": "full",
                        "family_query_quotas": {"single_fact_recall": 1},
                    },
                },
            }
        }
        frozen_selections = materialize_sampling_config(cfg, registry)
        self.assertEqual(list(frozen_selections), ["fixture"])
        self.assertEqual([q.query_id for q in frozen_selections["fixture"].queries], ["a1"])
        self.assertEqual([h.history_id for h in frozen_selections["fixture"].histories], ["h1"])

        manifest = {
            "selection_key": cfg["sampling"]["selection_key"],
            "selection_digest": selection_digest(frozen_selections),
            "query_manifest_sha256": query_manifest_sha256(frozen_selections),
            "sources": {
                src: {
                    "bundle_sha256": canonical_sha256(bundle),
                    "history_count": len(bundle.histories),
                    "query_count": len(bundle.queries),
                    "query_ids": [q.query_id for q in bundle.queries],
                }
                for src, bundle in sorted(frozen_selections.items())
            },
        }
        reloaded = materialize_daily_selection(
            sampling_config=cfg,
            source_registry=registry,
            frozen_manifest=manifest,
        )
        self.assertEqual(list(reloaded), ["fixture"])
        self.assertEqual([q.query_id for q in reloaded["fixture"].queries], ["a1"])

        missing_cfg = {
            "sampling": {
                **cfg["sampling"],
                "targeted_query_ids": ["a1", "does_not_exist"],
            }
        }
        with self.assertRaisesRegex(SourceRegistryError, "does_not_exist"):
            materialize_sampling_config(missing_cfg, registry)


if __name__ == "__main__":
    unittest.main()
