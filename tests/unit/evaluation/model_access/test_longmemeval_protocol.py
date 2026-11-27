import hashlib
import unittest

from template.evaluation.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.dataset_protocols.longmemeval import (
    LongMemEvalProtocol,
)
from template.evaluation.metrics.mem0_longmemeval_prompt import (
    ANSWER_GENERATION_PROMPT,
    JUDGE_PROMPT,
)


def _query(*, raw_family: str, abstention: bool = False) -> QueryCase:
    return QueryCase(
        query_id="lme-q1",
        history_id="lme-h1",
        question="When did Ada travel?",
        canonical_family=TaskFamily.ABSTENTION if abstention else TaskFamily.TEMPORAL_REASONING,
        raw_family=raw_family,
        response_contract=ResponseContract.ABSTENTION if abstention else ResponseContract.OPEN_ENDED,
        question_time="2024-06-01",
        evaluation=EvaluationSpec(
            profile_id="longmemeval-cleaned-2025-09",
            reference_answers=("the information is not enough",),
        ),
        tags={"abstention": abstention},
    )


class LongMemEvalProtocolTests(unittest.TestCase):
    def test_prompts_match_jiuwenmemory_revision(self):
        self.assertEqual(
            hashlib.sha256(ANSWER_GENERATION_PROMPT.encode()).hexdigest(),
            "59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf",
        )
        self.assertEqual(
            hashlib.sha256(JUDGE_PROMPT.encode()).hexdigest(),
            "c4dc2f6e34e92f9958b62222a0ed520b3ce80dede68bba164dc7961c27dae515",
        )

    def test_answer_and_judge_prompts_use_jiuwenmemory_rules(self):
        protocol = LongMemEvalProtocol()
        query = _query(raw_family="temporal-reasoning")
        answer = protocol.parse_answer("18 days")
        answer_input = protocol.build_answer_input(query, ["Ada left on June 2."])
        plan = protocol.build_judge_plan(query, answer)

        self.assertIn("Today's date is 2024-06-01", answer_input.prompt.messages[0].content)
        self.assertIn("Always try to answer", answer_input.prompt.messages[0].content)
        self.assertIn("<mem_thinking>", answer_input.prompt.messages[0].content)
        self.assertIn("Off-by-one", plan.requests[0].prompt.messages[0].content)
        self.assertIn("FINAL CHECK", plan.requests[0].prompt.messages[0].content)
        self.assertNotIn("Ada left on June 2", plan.requests[0].prompt.messages[0].content)

    def test_abstention_uses_the_same_unified_judge_with_gold_explanation(self):
        protocol = LongMemEvalProtocol()
        query = _query(raw_family="temporal-reasoning", abstention=True)
        plan = protocol.build_judge_plan(query, protocol.parse_answer("I do not know"))
        prompt = plan.requests[0].prompt.messages[0].content
        self.assertIn("Correct Answer: the information is not enough", prompt)
        self.assertIn("Abstention Matching", prompt)

    def test_judge_parser_accepts_thinking_then_yes(self):
        protocol = LongMemEvalProtocol()
        query = _query(raw_family="temporal-reasoning")
        answer = protocol.parse_answer("18 days")
        plan = protocol.build_judge_plan(query, answer)
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            ("<judge_thinking>checked</judge_thinking>\nyes",),
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.score, 1.0)


if __name__ == "__main__":
    unittest.main()
