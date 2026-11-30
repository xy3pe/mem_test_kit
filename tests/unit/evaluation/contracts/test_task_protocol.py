import unittest

from template.evaluation.contracts.benchmark import (
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.contracts.task_protocol import (
    AnswerInput,
    JudgeResult,
    ModelPrompt,
    PromptMessage,
)
from template.evaluation.contracts.specs import ContractError


class TaskProtocolContractTests(unittest.TestCase):
    def test_answer_input_has_no_gold_fields(self):
        answer = AnswerInput(
            query_id="q1",
            question="What?",
            task_family=TaskFamily.SINGLE_FACT_RECALL,
            response_contract=ResponseContract.OPEN_ENDED,
            contexts=("memory",),
            rendered_context_fragments=("memory",),
            prompt=ModelPrompt((PromptMessage("user", "question"),)),
        )
        self.assertFalse(hasattr(answer, "gold"))
        self.assertFalse(hasattr(answer, "expected_answer"))

    def test_judge_score_is_bounded(self):
        with self.assertRaises(ContractError):
            JudgeResult(score=1.2, passed=True)


if __name__ == "__main__":
    unittest.main()
