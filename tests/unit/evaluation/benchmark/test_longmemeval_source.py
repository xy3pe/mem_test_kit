import unittest
from pathlib import Path

from template.evaluation.benchmark.longmemeval_adapter import LongMemEvalDataset
from template.evaluation.benchmark.longmemeval_source import LongMemEvalSource
from template.evaluation.benchmark.source import SourceSelectionRequest
from template.evaluation.contracts.benchmark import ResponseContract, TaskFamily
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)


FIXTURE = Path("template/evaluation/smoke_test/longmemeval_mini.json")


class LongMemEvalSourceTests(unittest.TestCase):
    def setUp(self):
        dataset = LongMemEvalDataset(path=str(FIXTURE), top_k=200, answer_cutoff=50)
        self.source = LongMemEvalSource(
            source_version="fixture-v1",
            datasets={"longmemeval_s": dataset},
        )

    def test_canonical_bundle_maps_abstention_and_is_stable(self):
        request = SourceSelectionRequest(
            "longmemeval_s",
            {"single_fact_recall": 1, "abstention": 1},
            "campaign-1",
            {
                "evaluation_profile": "longmemeval-cleaned-2025-09",
                "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
            },
        )
        first = self.source.materialize(request)
        second = self.source.materialize(request)
        self.assertEqual(first, second)
        self.assertTrue(
            all(
                query.evaluation.qa_prompt_profile_id
                == DAILY_NATIVE_PROFILE_ID
                for query in first.queries
            )
        )
        self.assertEqual(len(first.histories), 2)
        by_question = {query.query_id: query for query in first.queries}
        self.assertEqual(by_question["lme_0"].canonical_family, TaskFamily.SINGLE_FACT_RECALL)
        self.assertEqual(
            by_question["lme_1_abs"].canonical_family,
            TaskFamily.ABSTENTION,
        )
        self.assertEqual(
            by_question["lme_1_abs"].response_contract,
            ResponseContract.ABSTENTION,
        )
        self.assertTrue(all(item.context_profile_id == "longmemeval_s" for item in first.histories))

    def test_unknown_profile_fails(self):
        request = SourceSelectionRequest(
            "s",
            {"single_fact_recall": 1},
            "campaign-1",
            {
                "evaluation_profile": "longmemeval-cleaned-2025-09",
                "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
            },
        )
        with self.assertRaises(ValueError):
            self.source.materialize(request)

    def test_missing_prompt_profile_fails(self):
        request = SourceSelectionRequest(
            "longmemeval_s",
            {"single_fact_recall": 1},
            "campaign-1",
            {"evaluation_profile": "longmemeval-cleaned-2025-09"},
        )
        with self.assertRaisesRegex(ValueError, "qa_prompt_profile"):
            self.source.materialize(request)


if __name__ == "__main__":
    unittest.main()
