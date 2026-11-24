import unittest

from template.evaluation.contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    TaskFamily,
)
from template.evaluation.contracts.specs import ContractError


PROFILE = ContextProfile("full", "full", None)


def history(history_id="h1", event_id="e1"):
    return HistoryCase(
        history_id=history_id,
        dataset_id="fixture",
        source_version="v1",
        context_profile_id="full",
        scope_org="fixture",
        scope_user=history_id,
        events=(
            HistoryEvent(
                event_id=event_id,
                turn_id=event_id,
                session_id="s1",
                role="user",
                content="hello",
            ),
        ),
    )


def query(query_id="q1", history_id="h1", question="hello?"):
    return QueryCase(
        query_id=query_id,
        history_id=history_id,
        question=question,
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="4",
    )


class BenchmarkContractTests(unittest.TestCase):
    def test_bundle_rejects_duplicate_ids_and_missing_history(self):
        with self.assertRaises(ContractError):
            BenchmarkBundle(
                "fixture",
                "v1",
                "map-v1",
                PROFILE,
                (history(),),
                (query("q1"), query("q1")),
            )
        with self.assertRaises(ContractError):
            BenchmarkBundle(
                "fixture",
                "v1",
                "map-v1",
                PROFILE,
                (history(),),
                (query(history_id="missing"),),
            )

    def test_same_question_text_with_different_query_ids_is_allowed(self):
        bundle = BenchmarkBundle(
            "fixture",
            "v1",
            "map-v1",
            PROFILE,
            (history(),),
            (query("q1", question="same"), query("q2", question="same")),
        )
        self.assertEqual(len(bundle.queries), 2)


if __name__ == "__main__":
    unittest.main()
