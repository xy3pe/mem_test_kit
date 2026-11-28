import hashlib
import unittest
from dataclasses import replace

from template.evaluation.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.dataset_protocols.beam import BEAMProtocol
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_BEAM_BATCH_OUTPUT_FORMAT,
    AML_BEAM_EQUIVALENCE_SYSTEM_PROMPT,
    AML_BEAM_UNIFIED_JUDGE_BASE_PROMPT,
    AML_COMPETITION_PROFILE_ID,
    DAILY_NATIVE_PROFILE_ID,
    get_qa_prompt_profile,
)


def _query(
    raw_family: str = "information_extraction",
    qa_prompt_profile_id: str = DAILY_NATIVE_PROFILE_ID,
) -> QueryCase:
    return QueryCase(
        query_id="beam:q1",
        history_id="beam:h1",
        question="What happened?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family=raw_family,
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="beam-b2da22e-official-rubric",
            qa_prompt_profile_id=qa_prompt_profile_id,
            rubric_items=("Mentions Paris", "Mentions June"),
        ),
    )


class BEAMProtocolTests(unittest.TestCase):
    def test_aml_prompts_match_frozen_revision(self):
        prompts = {
            AML_BEAM_UNIFIED_JUDGE_BASE_PROMPT: (
                "d349c9a8559bed9c14bfe2e624212225b09218ff864258a739229c15f4c8e869"
            ),
            AML_BEAM_BATCH_OUTPUT_FORMAT: (
                "8e9e4389ab97005cf6411ec1641919b0b22437eb2cee4da5fc39d0a83357599e"
            ),
            AML_BEAM_EQUIVALENCE_SYSTEM_PROMPT: (
                "8973ee9865910dfb4a7aa798f9be32692080962d171c92c98a2e66e3363c0825"
            ),
        }
        for prompt, expected in prompts.items():
            self.assertEqual(
                hashlib.sha256(prompt.encode()).hexdigest(),
                expected,
            )

    def test_rubric_items_are_judged_individually(self):
        protocol = BEAMProtocol(
            get_qa_prompt_profile("beam", DAILY_NATIVE_PROFILE_ID)
        )
        query = _query()
        answer = protocol.parse_answer("Paris in June")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(len(plan.requests), 2)
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            (
                '{"score":1.0,"reason":"covered"}',
                '{"score":0.5,"reason":"partial"}',
            ),
        )
        self.assertAlmostEqual(result.score, 0.75)
        self.assertIsNone(result.passed)

    def test_daily_single_rubric_still_uses_individual_parser(self):
        protocol = BEAMProtocol(
            get_qa_prompt_profile("beam", DAILY_NATIVE_PROFILE_ID)
        )
        query = replace(
            _query(),
            evaluation=replace(
                _query().evaluation,
                rubric_items=("Mentions Paris",),
            ),
        )
        answer = protocol.parse_answer("Paris")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(plan.metadata["rubric_mode"], "individual")
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            ('{"score":1.0,"reason":"covered"}',),
        )
        self.assertEqual(result.score, 1.0)

    def test_event_ordering_reports_tau_not_binary_accuracy(self):
        protocol = BEAMProtocol(
            get_qa_prompt_profile("beam", DAILY_NATIVE_PROFILE_ID)
        )
        query = _query("event_ordering")
        answer = protocol.parse_answer("Mentions Paris\nMentions June")
        plan = protocol.build_judge_plan(query, answer)
        rubric_outputs = ('{"score":1.0}', '{"score":1.0}')
        align_outputs = ("YES",) * 4
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            rubric_outputs + align_outputs,
        )
        self.assertEqual(result.metadata["tau_norm"], 1.0)
        self.assertEqual(result.score, 1.0)

    def test_aml_rubric_judge_is_one_question_aware_batch_request(self):
        protocol = BEAMProtocol(
            get_qa_prompt_profile("beam", AML_COMPETITION_PROFILE_ID)
        )
        query = _query(qa_prompt_profile_id=AML_COMPETITION_PROFILE_ID)
        answer = protocol.parse_answer("Paris in June")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(len(plan.requests), 1)
        prompt = plan.requests[0].prompt.messages[0].content
        self.assertIn("QUESTION (what the user asked): What happened?", prompt)
        self.assertIn("[0] Mentions Paris", prompt)
        self.assertIn('"scores": [', prompt)
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            (
                '{"scores":['
                '{"index":0,"score":1.0,"reason":"covered"},'
                '{"index":1,"score":0.5,"reason":"partial"}'
                "]}",
            ),
        )
        self.assertAlmostEqual(result.score, 0.75)
        self.assertEqual(result.metadata["rubric_count"], 2)

    def test_aml_event_ordering_skips_batch_output_before_alignment(self):
        protocol = BEAMProtocol(
            get_qa_prompt_profile("beam", AML_COMPETITION_PROFILE_ID)
        )
        query = _query(
            raw_family="event_ordering",
            qa_prompt_profile_id=AML_COMPETITION_PROFILE_ID,
        )
        answer = protocol.parse_answer("Mentions Paris\nMentions June")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(plan.metadata["rubric_mode"], "batch")
        batch = (
            '{"scores":['
            '{"index":0,"score":1.0,"reason":"first"},'
            '{"index":1,"score":1.0,"reason":"second"}'
            "]}"
        )
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            (batch, "YES", "YES", "YES", "YES"),
        )
        self.assertEqual(result.metadata["tau_norm"], 1.0)


if __name__ == "__main__":
    unittest.main()
