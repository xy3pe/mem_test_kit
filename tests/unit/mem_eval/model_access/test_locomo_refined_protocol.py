"""Unit tests for the LoCoMo Refined answer, judge, and lexical overlap protocol."""

from __future__ import annotations

import hashlib
import unittest

from mem_eval.common.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from mem_eval.model_access.dataset_protocols.locomo_refined import (
    _ANSWER_PROMPT,
    _JUDGE_PROMPT,
    _JUDGE_SYSTEM_PROMPT,
    LoCoMoRefinedProtocol,
)
from mem_eval.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_ACCURACY_PROMPT,
    AML_COMPETITION_PROFILE_ID,
    AML_OPEN_ENDED_ANSWER_TEMPLATE,
    DAILY_NATIVE_PROFILE_ID,
    get_qa_prompt_profile,
)


def _query() -> QueryCase:
    return QueryCase(
        query_id="conv-1#q0",
        history_id="conv-1",
        question="Where did Ada go?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="4",
        response_contract=ResponseContract.OPEN_ENDED,
        question_time="May 08, 2023",
        evaluation=EvaluationSpec(
            profile_id="locomo-refined-v1.0.0",
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
            reference_answers=("Paris", "France"),
        ),
    )


class LoCoMoRefinedProtocolTests(unittest.TestCase):
    def test_prompts_match_jiuwenmemory_revision(self) -> None:
        self.assertEqual(
            hashlib.sha256(_ANSWER_PROMPT.encode()).hexdigest(),
            "9048496e3dd29347f45d6b6fd426217be0b91e3a982eace822f06f203f0fdbfb",
        )
        self.assertEqual(
            hashlib.sha256(_JUDGE_SYSTEM_PROMPT.encode()).hexdigest(),
            "36c007917faf1ab84516cdca577fb523711a9b993706fbae8ae37806e6f9adcc",
        )
        self.assertEqual(
            hashlib.sha256(_JUDGE_PROMPT.encode()).hexdigest(),
            "d248e056d993725e28fba8d16ca7081f0b59deae272ef294f3c6b00d48eac02b",
        )

    def test_answer_prompt_uses_jiuwenmemory_reasoning_and_reference_date(self) -> None:
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", DAILY_NATIVE_PROFILE_ID)
        )
        prompt = (
            protocol.build_answer_input(
                _query(),
                ["Ada visited Paris.", "She stayed for three days."],
            )
            .prompt.messages[0]
            .content
        )

        self.assertIn("## Step 1: SCAN ALL MEMORIES", prompt)
        self.assertIn("## Step 5: TEMPORAL GROUNDING", prompt)
        self.assertIn("These conversations took place around May 08, 2023.", prompt)
        self.assertIn("(unknown date) Ada visited Paris.", prompt)
        self.assertIn('give your final answer after "ANSWER:"', prompt)

    def test_multiple_gold_candidates_use_any_match(self) -> None:
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", DAILY_NATIVE_PROFILE_ID)
        )
        query = _query()
        answer = protocol.parse_answer("Paris")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(len(plan.requests), 2)
        self.assertTrue(all("Paris" in item.prompt.messages[1].content for item in plan.requests))
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            ('{"label":"WRONG"}', '{"label":"CORRECT"}'),
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.metadata["passed_reference_index"], 1)

    def test_judge_prompt_has_no_retrieved_memory(self) -> None:
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", DAILY_NATIVE_PROFILE_ID)
        )
        query = _query()
        answer = protocol.parse_answer("Paris")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(plan.requests[0].prompt.messages[0].role, "system")
        prompt = plan.requests[0].prompt.messages[1].content
        self.assertIn("PARTIAL CREDIT", prompt)
        self.assertNotIn("Retrieved evidence", prompt)
        self.assertNotIn("Ada visited Paris", prompt)

    def test_aml_prompts_are_frozen_and_use_flat_speaker_fallback(self) -> None:
        self.assertEqual(
            hashlib.sha256(AML_OPEN_ENDED_ANSWER_TEMPLATE.encode()).hexdigest(),
            "4b0b989c9a10f8103e4b999065e1abfb66a20f074e91920e3724f5e0e1cc24ec",
        )
        self.assertEqual(
            hashlib.sha256(AML_ACCURACY_PROMPT.encode()).hexdigest(),
            "44b751660e4e0950ee640b14207a0ab7d519c4558374d429b6bf262d9871d6ff",
        )
        query = QueryCase(
            query_id="conv-1#q0",
            history_id="conv-1",
            question="Where did Ada go?",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="4",
            response_contract=ResponseContract.OPEN_ENDED,
            evaluation=EvaluationSpec(
                profile_id="locomo-refined-v1.0.0",
                qa_prompt_profile_id=AML_COMPETITION_PROFILE_ID,
                reference_answers=("Paris",),
            ),
        )
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", AML_COMPETITION_PROFILE_ID)
        )
        prompt = (
            protocol.build_answer_input(
                query,
                ["Ada visited Paris.", "She liked museums."],
            )
            .prompt.messages[0]
            .content
        )
        self.assertIn("Memories for user speaker 1:", prompt)
        self.assertIn("Ada visited Paris.\nShe liked museums.", prompt)
        self.assertIn("Memories for user speaker 2:\n\n\n</memories>", prompt)
        judge = protocol.build_judge_plan(query, protocol.parse_answer("Paris")).requests[0].prompt
        self.assertEqual(len(judge.messages), 1)
        self.assertIn('"label": "CORRECT" or "WRONG"', judge.messages[0].content)


if __name__ == "__main__":
    unittest.main()
