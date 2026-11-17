import unittest

from template.evaluation.contracts.benchmark import (
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.llm_call import LLMResult
from template.evaluation.model_access.task_protocol_runner import TaskProtocolRunner
from template.evaluation.model_access.task_protocols import (
    DEFAULT_TASK_PROTOCOL_RESOLVER,
)


class FakeAdapter:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def chat_result(self, messages, **options):
        self.calls.append((messages, options))
        return self.results.pop(0)


def _result(content, *, cache_status, prompt_tokens, completion_tokens):
    return LLMResult(
        content=content,
        usage={
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
        correlation_id="corr",
        cache_status=cache_status,
        attempts=1,
    )


class TaskProtocolRunnerTests(unittest.TestCase):
    def test_executes_answer_and_judge_with_usage_and_cache(self):
        query = QueryCase(
            query_id="q1",
            history_id="h1",
            question="Where did Ada travel?",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single_fact_recall",
            response_contract=ResponseContract.OPEN_ENDED,
            question_time="2024-01-01",
            gold="Paris",
            evidence_event_ids=("e1",),
            answer_session_ids=("s1",),
        )
        protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
            query, source_id="fixture", domain="text"
        )
        answer = FakeAdapter(
            [
                _result(
                    "Paris",
                    cache_status="miss",
                    prompt_tokens=10,
                    completion_tokens=2,
                )
            ]
        )
        judge = FakeAdapter(
            [
                _result(
                    '{"score":1,"passed":true,"rationale":"matches"}',
                    cache_status="hit",
                    prompt_tokens=20,
                    completion_tokens=3,
                )
            ]
        )

        execution = TaskProtocolRunner(
            protocol=protocol,
            binding=binding,
            answer_adapter=answer,
            judge_adapter=judge,
        ).execute(
            query,
            ["[user] Ada booked a trip to the French capital."],
            context_session_ids=(("s1",),),
        )

        self.assertEqual(execution.answer.answer, "Paris")
        self.assertTrue(execution.judge.passed)
        self.assertEqual(execution.judge.score, 1.0)
        self.assertEqual(execution.cache_status, "unknown")
        self.assertEqual(execution.upstream_requests, 1)
        self.assertEqual(execution.prompt_tokens, 30)
        self.assertEqual(execution.completion_tokens, 5)
        self.assertNotIn("Paris", str(answer.calls[0][0][1]["content"]))
        self.assertIn("Expected answer", judge.calls[0][0][1]["content"])

    def test_both_cache_hits_are_reported_as_hit(self):
        query = QueryCase(
            query_id="q1",
            history_id="h1",
            question="What is remembered?",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single_fact_recall",
            gold="blue",
        )
        protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
            query, source_id="fixture", domain="text"
        )
        answer = FakeAdapter(
            [_result("blue", cache_status="hit", prompt_tokens=1, completion_tokens=1)]
        )
        judge = FakeAdapter(
            [
                _result(
                    '{"score":1,"passed":true}',
                    cache_status="hit",
                    prompt_tokens=1,
                    completion_tokens=1,
                )
            ]
        )

        execution = TaskProtocolRunner(
            protocol=protocol,
            binding=binding,
            answer_adapter=answer,
            judge_adapter=judge,
        ).execute(query, ["blue"])

        self.assertEqual(execution.cache_status, "hit")
        self.assertEqual(execution.upstream_requests, 0)


if __name__ == "__main__":
    unittest.main()
