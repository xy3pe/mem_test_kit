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
    def test_answer_and_judge_prompts_are_source_native(self):
        protocol = LongMemEvalProtocol()
        query = _query(raw_family="temporal-reasoning")
        answer = protocol.parse_answer("18 days")
        answer_input = protocol.build_answer_input(query, ["Ada left on June 2."])
        plan = protocol.build_judge_plan(query, answer)

        self.assertIn("Current Date: 2024-06-01", answer_input.prompt.messages[0].content)
        self.assertNotIn("not enough", answer_input.prompt.messages[0].content)
        self.assertIn("off-by-one", plan.requests[0].prompt.messages[0].content)
        self.assertNotIn("Ada left on June 2", plan.requests[0].prompt.messages[0].content)

    def test_abstention_override_uses_unanswerable_prompt(self):
        protocol = LongMemEvalProtocol()
        query = _query(raw_family="temporal-reasoning", abstention=True)
        plan = protocol.build_judge_plan(query, protocol.parse_answer("I do not know"))
        self.assertIn("unanswerable question", plan.requests[0].prompt.messages[0].content)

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
