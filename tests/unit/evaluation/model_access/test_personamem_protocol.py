import unittest

from template.evaluation.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.dataset_protocols.personamem import (
    PersonaMemMCQProtocol,
    PersonaMemOpenEndedProtocol,
)


def _query(*, profile_id: str) -> QueryCase:
    return QueryCase(
        query_id="persona:1:query:0",
        history_id="1",
        question="What drink?",
        canonical_family=TaskFamily.PREFERENCE_PERSONALIZATION,
        raw_family="neutral_preferences",
        response_contract=ResponseContract.MCQ4,
        evaluation=EvaluationSpec(
            profile_id=profile_id,
            reference_answers=("tea",),
            answer_options=("tea", "coffee", "juice", "water"),
            metadata={
                "correct_option_letter": "A",
                "preference": "likes tea",
            },
        ),
    )


class PersonaMemProtocolTests(unittest.TestCase):
    def test_mcq_judge_is_deterministic_and_does_not_call_llm(self):
        protocol = PersonaMemMCQProtocol()
        query = _query(profile_id="personamem-v2-official-mcq")
        answer = protocol.parse_answer("Final Answer: A")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(plan.mode, "deterministic")
        self.assertEqual(plan.requests, ())
        result = protocol.parse_judge_results(query, answer, plan, ())
        self.assertTrue(result.passed)

    def test_mcq_no_option_is_scored_incorrect_without_llm_judge(self):
        protocol = PersonaMemMCQProtocol()
        query = _query(profile_id="personamem-v2-official-mcq")
        answer = protocol.parse_answer("Final Answer: None")
        plan = protocol.build_judge_plan(query, answer)
        result = protocol.parse_judge_results(query, answer, plan, ())
        self.assertEqual(answer.answer, "INVALID")
        self.assertTrue(answer.metadata["invalid_answer"])
        self.assertFalse(result.passed)
        self.assertEqual(result.score, 0.0)
        self.assertEqual(plan.requests, ())

    def test_mcq_answer_prompt_does_not_mark_correct_option(self):
        protocol = PersonaMemMCQProtocol()
        query = _query(profile_id="personamem-v2-official-mcq")
        prompt = protocol.build_answer_input(query, ["I drink tea every day."]).prompt
        self.assertIn("A. tea", prompt.messages[0].content)
        self.assertNotIn("correct_option_letter", prompt.messages[0].content)

    def test_open_ended_judge_uses_preference_only(self):
        protocol = PersonaMemOpenEndedProtocol()
        query = _query(profile_id="personamem-v2-official-open-ended-narrow")
        answer = protocol.parse_answer("Try green tea.")
        plan = protocol.build_judge_plan(query, answer)
        prompt = plan.requests[0].prompt.messages[0].content
        self.assertIn("likes tea", prompt)
        self.assertNotIn("I drink tea every day", prompt)


if __name__ == "__main__":
    unittest.main()
