import unittest

from template.evaluation.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.dataset_protocols.registry import (
    DatasetProtocolResolutionError,
    DEFAULT_DATASET_PROTOCOL_RESOLVER,
)


def _query(profile_id: str) -> QueryCase:
    return QueryCase(
        query_id="q1",
        history_id="h1",
        question="Question",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single-session-user",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(profile_id=profile_id),
    )


class DatasetProtocolResolverTests(unittest.TestCase):
    def test_resolves_each_official_profile_exactly(self):
        cases = {
            "longmemeval": "longmemeval-cleaned-2025-09",
            "locomo_refined": "locomo-refined-v1.0.0",
            "personamem": "personamem-v2-official-mcq",
            "beam": "beam-b2da22e-official-rubric",
        }
        expected = {
            "longmemeval": "longmemeval.cleaned-2025-09.v1",
            "locomo_refined": "locomo.refined-1.0.0.v1",
            "personamem": "personamem.v2.official-mcq.v1",
            "beam": "beam.b2da22e.official-rubric.v1",
        }
        for source_id, profile_id in cases.items():
            protocol, binding = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                _query(profile_id),
                source_id=source_id,
            )
            self.assertEqual(protocol.protocol_id, expected[source_id])
            self.assertEqual(binding.resolved_protocol, expected[source_id])
            self.assertIsNone(binding.fallback_reason)

    def test_unknown_profile_fails_without_generic_fallback(self):
        with self.assertRaises(DatasetProtocolResolutionError):
            DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                _query("generic-fallback"),
                source_id="longmemeval",
            )

    def test_source_profile_mismatch_fails(self):
        with self.assertRaises(DatasetProtocolResolutionError):
            DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                _query("locomo-refined-v1.0.0"),
                source_id="beam",
            )


if __name__ == "__main__":
    unittest.main()
