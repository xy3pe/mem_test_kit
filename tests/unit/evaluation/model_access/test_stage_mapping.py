import unittest

from template.evaluation.model_access.common_call import CallPolicy
from template.evaluation.model_access.llm_stage import (
    cache_profile_for_stage,
    LLMStage,
    parse_stage,
    protocol_issue,
    resolve_stage_policy,
)


def policy_config() -> dict[str, object]:
    return {
        "construction_llm_max_attempts": 4,
        "construction_llm_deadline_seconds": 100,
        "construction_llm_attempt_timeout_seconds": 10,
        "construction_llm_backoff_seconds": [0, 1, 2],
        "qa_llm_max_attempts": 6,
        "qa_llm_deadline_seconds": 200,
        "qa_llm_attempt_timeout_seconds": 20,
        "qa_llm_backoff_seconds": [0],
        "query_rewrite_llm_max_attempts": 1,
        "query_rewrite_llm_deadline_seconds": 60,
        "query_rewrite_llm_attempt_timeout_seconds": 30,
        "query_rewrite_llm_backoff_seconds": [0],
        "empty_output_max_attempts": 2,
    }


class StageMappingTests(unittest.TestCase):
    def test_every_stage_has_an_explicit_profile(self) -> None:
        construction = {
            LLMStage.EXTRACT,
            LLMStage.DEDUP_SINGLE,
            LLMStage.DEDUP_BATCH,
            LLMStage.MERGE,
        }
        config = policy_config()
        for stage in LLMStage:
            resolved = resolve_stage_policy(stage, config.get)
            if stage in construction:
                expected = "construction"
            elif stage == LLMStage.QUERY_REWRITE:
                expected = "query_rewrite"
            else:
                expected = "qa"
            self.assertEqual(resolved.profile, expected, stage.value)

    def test_query_rewrite_has_one_bounded_attempt(self) -> None:
        policy = resolve_stage_policy(
            LLMStage.QUERY_REWRITE, policy_config().get
        ).call
        self.assertEqual(policy.max_attempts, 1)
        self.assertEqual(policy.empty_output_max_attempts, 1)
        self.assertEqual(policy.deadline_seconds, 60)
        self.assertEqual(policy.attempt_timeout_seconds, 30)

    def test_unknown_stage_fails_closed(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown LLM stage"):
            parse_stage("dedup")

    def test_construction_cache_profiles_are_explicit_and_qa_stays_bypass(self) -> None:
        self.assertEqual(cache_profile_for_stage(LLMStage.EXTRACT), "extract-v1")
        self.assertEqual(
            cache_profile_for_stage(LLMStage.DEDUP_SINGLE), "dedup-single-v1"
        )
        self.assertEqual(
            cache_profile_for_stage(LLMStage.DEDUP_BATCH), "dedup-batch-v1"
        )
        for stage in (
            LLMStage.MERGE,
            LLMStage.QUERY_REWRITE,
            LLMStage.ANSWER,
            LLMStage.JUDGE,
        ):
            self.assertEqual(cache_profile_for_stage(stage), "")

    def test_invalid_call_policy_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            CallPolicy(max_attempts=0, deadline_seconds=1, attempt_timeout_seconds=1)
        with self.assertRaises(ValueError):
            CallPolicy(max_attempts=1, deadline_seconds=0, attempt_timeout_seconds=1)

    def test_protocol_shape_depends_on_explicit_stage(self) -> None:
        self.assertEqual(protocol_issue(LLMStage.DEDUP_SINGLE, "{}"), "")
        self.assertEqual(
            protocol_issue(LLMStage.DEDUP_SINGLE, "[]"),
            "expected_json_object",
        )
        self.assertEqual(
            protocol_issue(LLMStage.DEDUP_BATCH, "{}"),
            "expected_json_array",
        )
        self.assertEqual(protocol_issue(LLMStage.ANSWER, "plain text"), "")
        self.assertEqual(protocol_issue(LLMStage.QUERY_REWRITE, "plain text"), "")
        self.assertEqual(protocol_issue(LLMStage.QUERY_REWRITE, "  "), "empty_output")
        self.assertEqual(protocol_issue(LLMStage.MERGE, "merged"), "")


if __name__ == "__main__":
    unittest.main()
