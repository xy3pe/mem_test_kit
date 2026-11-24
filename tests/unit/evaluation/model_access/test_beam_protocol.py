import unittest

from template.evaluation.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.dataset_protocols.beam import BEAMProtocol


def _query(raw_family: str = "information_extraction") -> QueryCase:
    return QueryCase(
        query_id="beam:q1",
        history_id="beam:h1",
        question="What happened?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family=raw_family,
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="beam-b2da22e-official-rubric",
            rubric_items=("Mentions Paris", "Mentions June"),
        ),
    )


class BEAMProtocolTests(unittest.TestCase):
    def test_rubric_items_are_judged_individually(self):
        protocol = BEAMProtocol()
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

    def test_event_ordering_reports_tau_not_binary_accuracy(self):
        protocol = BEAMProtocol()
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


if __name__ == "__main__":
    unittest.main()
