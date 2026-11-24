import unittest

from template.evaluation.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.dataset_protocols.locomo_refined import (
    LoCoMoRefinedProtocol,
)


def _query() -> QueryCase:
    return QueryCase(
        query_id="conv-1#q0",
        history_id="conv-1",
        question="Where did Ada go?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="4",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="locomo-refined-v1.0.0",
            reference_answers=("Paris", "France"),
        ),
    )


class LoCoMoRefinedProtocolTests(unittest.TestCase):
    def test_multiple_gold_candidates_use_any_match(self):
        protocol = LoCoMoRefinedProtocol()
        query = _query()
        answer = protocol.parse_answer("Paris")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(len(plan.requests), 2)
        self.assertTrue(all("Paris" in item.prompt.messages[0].content for item in plan.requests))
        result = protocol.parse_judge_results(
            query,
            answer,
            plan,
            ('{"label":"WRONG"}', '{"label":"CORRECT"}'),
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.metadata["passed_reference_index"], 1)

    def test_judge_prompt_has_no_retrieved_memory(self):
        protocol = LoCoMoRefinedProtocol()
        query = _query()
        answer = protocol.parse_answer("Paris")
        plan = protocol.build_judge_plan(query, answer)
        prompt = plan.requests[0].prompt.messages[0].content
        self.assertNotIn("Retrieved evidence", prompt)
        self.assertNotIn("[memory-1]", prompt)


if __name__ == "__main__":
    unittest.main()
