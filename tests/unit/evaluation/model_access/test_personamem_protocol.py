import hashlib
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
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_COMPETITION_PROFILE_ID,
    DAILY_NATIVE_PROFILE_ID,
    PERSONAMEM_MCQ_PROMPT_TEMPLATE,
    PERSONAMEM_NARROW_NEGATIVE,
    PERSONAMEM_NARROW_POSITIVE,
    PERSONAMEM_RECALL_SUFFIX,
    get_qa_prompt_profile,
)


def _query(
    *,
    profile_id: str,
    qa_prompt_profile_id: str = DAILY_NATIVE_PROFILE_ID,
) -> QueryCase:
    return QueryCase(
        query_id="persona:1:query:0",
        history_id="1",
        question="What drink?",
        canonical_family=TaskFamily.PREFERENCE_PERSONALIZATION,
        raw_family="neutral_preferences",
        response_contract=ResponseContract.MCQ4,
        evaluation=EvaluationSpec(
            profile_id=profile_id,
            qa_prompt_profile_id=qa_prompt_profile_id,
            reference_answers=("tea",),
            answer_options=("tea", "coffee", "juice", "water"),
            metadata={
                "correct_option_letter": "A",
                "preference": "likes tea",
            },
        ),
    )


class PersonaMemProtocolTests(unittest.TestCase):
    def test_prompts_match_aml_v2_revision(self):
        expected = {
            PERSONAMEM_RECALL_SUFFIX: (
                "ae790c38a31a4136ffe0b8aa1f8a441666d18a010dc1b191a33d923093e15f2a"
            ),
            PERSONAMEM_MCQ_PROMPT_TEMPLATE: (
                "075d4aadf336f9af0ada074f14c7a70882f419c37d9c0b90ef7652a6477d8950"
            ),
            PERSONAMEM_NARROW_POSITIVE: (
                "f462671eceeb4ef07610b3e13afc8312c6622def032539062951b584375e87b5"
            ),
            PERSONAMEM_NARROW_NEGATIVE: (
                "1f0d8e0276fd4059e2364fb1da57ce89a12550629933901f96aaa84493427a0f"
            ),
        }
        for prompt, digest in expected.items():
            self.assertEqual(hashlib.sha256(prompt.encode()).hexdigest(), digest)

    def test_mcq_judge_is_deterministic_and_does_not_call_llm(self):
        protocol = PersonaMemMCQProtocol(
            get_qa_prompt_profile("personamem", DAILY_NATIVE_PROFILE_ID)
        )
        query = _query(profile_id="personamem-v2-official-mcq")
        answer = protocol.parse_answer("Final Answer: A")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(plan.mode, "deterministic")
        self.assertEqual(plan.requests, ())
        result = protocol.parse_judge_results(query, answer, plan, ())
        self.assertTrue(result.passed)

    def test_mcq_no_option_is_scored_incorrect_without_llm_judge(self):
        protocol = PersonaMemMCQProtocol(
            get_qa_prompt_profile("personamem", DAILY_NATIVE_PROFILE_ID)
        )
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
        protocol = PersonaMemMCQProtocol(
            get_qa_prompt_profile("personamem", DAILY_NATIVE_PROFILE_ID)
        )
        query = _query(profile_id="personamem-v2-official-mcq")
        prompt = protocol.build_answer_input(query, ["I drink tea every day."]).prompt
        self.assertIn("A. tea", prompt.messages[0].content)
        self.assertNotIn("correct_option_letter", prompt.messages[0].content)

    def test_open_ended_judge_uses_preference_only(self):
        protocol = PersonaMemOpenEndedProtocol(
            get_qa_prompt_profile("personamem", DAILY_NATIVE_PROFILE_ID)
        )
        query = _query(profile_id="personamem-v2-official-open-ended-narrow")
        answer = protocol.parse_answer("Try green tea.")
        plan = protocol.build_judge_plan(query, answer)
        prompt = plan.requests[0].prompt.messages[0].content
        self.assertIn("likes tea", prompt)
        self.assertNotIn("I drink tea every day", prompt)

    def test_aml_mcq_uses_official_instruction_and_deterministic_judge(self):
        protocol = PersonaMemMCQProtocol(
            get_qa_prompt_profile(
                "personamem",
                AML_COMPETITION_PROFILE_ID,
            )
        )
        query = _query(
            profile_id="personamem-v2-official-mcq",
            qa_prompt_profile_id=AML_COMPETITION_PROFILE_ID,
        )
        prompt = protocol.build_answer_input(
            query,
            ["I drink tea every day."],
        ).prompt
        self.assertEqual(len(prompt.messages), 3)
        self.assertEqual(
            [message.role for message in prompt.messages],
            ["user", "user", "system"],
        )
        self.assertIn(
            "Please choose the best answer from the following options:",
            prompt.messages[2].content,
        )
        self.assertIn(
            "Please recall my related preferences",
            prompt.messages[1].content,
        )
        plan = protocol.build_judge_plan(query, protocol.parse_answer("Final Answer: A"))
        self.assertEqual(plan.mode, "deterministic")
        self.assertEqual(plan.requests, ())

    def test_aml_open_ended_query_and_suffix_are_preserved(self):
        protocol = PersonaMemOpenEndedProtocol(
            get_qa_prompt_profile(
                "personamem",
                AML_COMPETITION_PROFILE_ID,
            )
        )
        query = _query(
            profile_id="personamem-v2-official-open-ended-narrow",
            qa_prompt_profile_id=AML_COMPETITION_PROFILE_ID,
        )
        prompt = protocol.build_answer_input(
            query,
            ["I drink tea every day."],
        ).prompt.messages
        self.assertEqual(
            [message.role for message in prompt],
            ["user", "user"],
        )
        self.assertIn("I drink tea every day.", prompt[0].content)
        self.assertIn(
            "What drink? Please recall my related preferences",
            prompt[1].content,
        )


if __name__ == "__main__":
    unittest.main()
