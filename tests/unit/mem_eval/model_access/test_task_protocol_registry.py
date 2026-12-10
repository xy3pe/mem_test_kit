"""Unit tests for exact dataset protocol resolution."""

from __future__ import annotations

import unittest

from mem_eval.common.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from mem_eval.common.contracts.specs import canonical_sha256
from mem_eval.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_COMPETITION_PROFILE_ID,
    DAILY_NATIVE_PROFILE_ID,
)
from mem_eval.model_access.dataset_protocols.registry import (
    DEFAULT_DATASET_PROTOCOL_RESOLVER,
    DatasetProtocolResolutionError,
)


def _query(
    profile_id: str,
    qa_prompt_profile_id: str = DAILY_NATIVE_PROFILE_ID,
) -> QueryCase:
    return QueryCase(
        query_id="q1",
        history_id="h1",
        question="Question",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single-session-user",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id=profile_id,
            qa_prompt_profile_id=qa_prompt_profile_id,
        ),
    )


class DatasetProtocolResolverTests(unittest.TestCase):
    def test_resolves_each_official_profile_exactly(self) -> None:
        cases = {
            "longmemeval": "longmemeval-cleaned-2025-09",
            "locomo_refined": "locomo-refined-v1.0.0",
            "personamem": "personamem-v2-official-mcq",
            "beam": "beam-b2da22e-official-rubric",
        }
        expected = {
            "longmemeval": "longmemeval.cleaned-2025-09.v2",
            "locomo_refined": "locomo.refined-1.0.0.v2",
            "personamem": "personamem.v2.official-mcq.v1",
            "beam": "beam.b2da22e.official-rubric.v1",
        }
        for source_id, profile_id in cases.items():
            for qa_prompt_profile_id in (DAILY_NATIVE_PROFILE_ID, AML_COMPETITION_PROFILE_ID):
                protocol, binding = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                    _query(profile_id, qa_prompt_profile_id),
                    source_id=source_id,
                )
                self.assertEqual(protocol.protocol_id, expected[source_id])
                self.assertEqual(binding.resolved_protocol, expected[source_id])
                self.assertEqual(binding.qa_prompt_profile_id, qa_prompt_profile_id)
                self.assertIsNone(binding.fallback_reason)

    def test_personamem_registers_both_evaluation_profiles_for_both_prompt_profiles(self) -> None:
        self.assertEqual(len(DEFAULT_DATASET_PROTOCOL_RESOLVER.profiles()), 15)
        personamem_profiles = [
            profile
            for profile in DEFAULT_DATASET_PROTOCOL_RESOLVER.profiles()
            if profile[0] == "personamem"
        ]
        self.assertEqual(len(personamem_profiles), 4)

    def test_resolves_five_extended_daily_v1_profiles(self) -> None:
        cases = (
            (
                "groupmembench",
                "groupmembench-semantic-qa-v1",
                "groupmembench-qa-v1",
                "groupmembench.semantic-qa.v1",
            ),
            (
                "halumem",
                "halumem-qa-three-way-v1",
                "halumem-qa-v1",
                "halumem.qa-three-way.v1",
            ),
            (
                "lifebench_zh",
                "lifebench-zh-score-points-v2",
                "daily-zh-grounded-qa-v1",
                "lifebench_zh.score-points.v2",
            ),
            (
                "perltqa_zh",
                "perltqa-zh-reference-answer-v1",
                "daily-zh-grounded-qa-v1",
                "perltqa_zh.reference-answer.v1",
            ),
            (
                "timlmembench_zh",
                "timlmembench-zh-answer-policy-v1",
                "daily-zh-grounded-qa-v1",
                "timlmembench_zh.answer-policy.v1",
            ),
        )
        for source_id, profile_id, qa_prompt_profile_id, expected_protocol in cases:
            protocol, binding = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                _query(profile_id, qa_prompt_profile_id),
                source_id=source_id,
            )
            self.assertEqual(protocol.protocol_id, expected_protocol)
            self.assertEqual(binding.resolved_protocol, expected_protocol)
            self.assertEqual(binding.qa_prompt_profile_id, qa_prompt_profile_id)
            self.assertIsNone(binding.fallback_reason)

    def test_unknown_profile_fails_without_generic_fallback(self) -> None:
        with self.assertRaises(DatasetProtocolResolutionError):
            DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                _query("generic-fallback"),
                source_id="longmemeval",
            )

    def test_source_profile_mismatch_fails(self) -> None:
        with self.assertRaises(DatasetProtocolResolutionError):
            DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                _query("locomo-refined-v1.0.0"),
                source_id="beam",
            )

    def test_unknown_prompt_profile_fails_without_prompt_fallback(self) -> None:
        with self.assertRaisesRegex(
            DatasetProtocolResolutionError,
            "qa_prompt_profile='unknown'",
        ):
            DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                _query("longmemeval-cleaned-2025-09", "unknown"),
                source_id="longmemeval",
            )

    def test_prompt_profile_changes_query_identity(self) -> None:
        profile_id = "longmemeval-cleaned-2025-09"
        self.assertNotEqual(
            canonical_sha256(_query(profile_id, DAILY_NATIVE_PROFILE_ID)),
            canonical_sha256(_query(profile_id, AML_COMPETITION_PROFILE_ID)),
        )


if __name__ == "__main__":
    unittest.main()
