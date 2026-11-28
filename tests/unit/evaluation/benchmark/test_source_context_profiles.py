import unittest
from pathlib import Path

from template.evaluation.benchmark.longmemeval_adapter import LongMemEvalDataset
from template.evaluation.benchmark.longmemeval_source import LongMemEvalSource
from template.evaluation.benchmark.selection import selection_fingerprint
from template.evaluation.benchmark.source import SourceSelectionRequest
from template.evaluation.contracts.specs import canonical_sha256
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)


class SourceContextProfileTests(unittest.TestCase):
    def test_profile_is_explicit_and_changes_bundle_identity(self):
        path = str(Path("template/evaluation/smoke_test/longmemeval_mini.json"))
        dataset = LongMemEvalDataset(path=path, top_k=200, answer_cutoff=50)
        source = LongMemEvalSource(
            source_version="fixture-v1",
            datasets={"longmemeval_s": dataset, "longmemeval_m": dataset},
        )
        self.assertEqual(
            set(source.capabilities().context_profiles),
            {"longmemeval_s", "longmemeval_m"},
        )
        quotas = {"single_fact_recall": 1}
        options = {
            "evaluation_profile": "longmemeval-cleaned-2025-09",
            "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
        }
        first = source.materialize(
            SourceSelectionRequest(
                "longmemeval_s", quotas, "campaign-1", options
            )
        )
        second = source.materialize(
            SourceSelectionRequest(
                "longmemeval_m", quotas, "campaign-1", options
            )
        )
        self.assertNotEqual(canonical_sha256(first), canonical_sha256(second))
        self.assertNotEqual(
            selection_fingerprint(first, "b" * 64),
            selection_fingerprint(second, "b" * 64),
        )


if __name__ == "__main__":
    unittest.main()
