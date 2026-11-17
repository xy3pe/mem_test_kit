import unittest

from template.evaluation.contracts.benchmark import QueryCase, TaskFamily
from template.evaluation.model_access.task_protocols import (
    DEFAULT_TASK_PROTOCOLS,
    DEFAULT_TASK_PROTOCOL_RESOLVER,
    PromptedTaskProtocol,
    TaskProtocolRegistry,
    TaskProtocolRegistryError,
    TaskProtocolResolver,
)
from template.evaluation.contracts.benchmark import ResponseContract


def query(family=TaskFamily.PREFERENCE_PERSONALIZATION):
    return QueryCase(
        query_id="q1",
        history_id="h1",
        question="Recommend something",
        canonical_family=family,
        raw_family=family.value,
        gold="gold",
    )


class TaskProtocolRegistryTests(unittest.TestCase):
    def test_default_resolution_and_gold_isolation(self):
        protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
            query(), source_id="personamem", domain="text"
        )
        self.assertEqual(protocol.protocol_id, "personalized.v1")
        self.assertEqual(binding.resolved_protocol, "personalized.v1")
        answer_input = protocol.build_answer_input(query(), ["context"])
        self.assertNotEqual(answer_input.question, "gold")
        judge_input = protocol.build_judge_input(
            query(), protocol.parse_answer("answer"), ["context"]
        )
        self.assertEqual(judge_input.expected_answer, "gold")

    def test_registry_rejects_duplicate_id(self):
        registry = TaskProtocolRegistry()
        protocol = PromptedTaskProtocol(
            "test.v1",
            ResponseContract.OPEN_ENDED,
            "answer",
            "judge",
        )
        registry.register(protocol)
        with self.assertRaises(TaskProtocolRegistryError):
            registry.register(protocol)

    def test_all_canonical_families_have_protocols(self):
        for family in TaskFamily:
            protocol, _ = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
                query(family), source_id="fixture", domain="text"
            )
            self.assertIn(protocol.protocol_id, DEFAULT_TASK_PROTOCOLS.ids())

    def test_judge_accepts_markdown_fenced_json(self):
        protocol = PromptedTaskProtocol(
            "test.v1", ResponseContract.OPEN_ENDED, "answer", "judge"
        )
        result = protocol.parse_judge(
            '```json\n{"score": 1, "passed": true, "rationale": "ok"}\n```'
        )
        self.assertEqual(result.score, 1.0)
        self.assertTrue(result.passed)
        self.assertEqual(result.rationale, "ok")

    def test_source_default_precedes_global_default(self):
        resolver = TaskProtocolResolver(
            DEFAULT_TASK_PROTOCOLS,
            family_bindings={},
            source_bindings={
                "fixture": {TaskFamily.TEMPORAL_REASONING: "latest_value.v1"}
            },
            global_bindings={
                TaskFamily.TEMPORAL_REASONING: "temporal.v1"
            },
        )
        protocol, binding = resolver.resolve(
            query(TaskFamily.TEMPORAL_REASONING),
            source_id="fixture",
            domain="text",
        )
        self.assertEqual(protocol.protocol_id, "latest_value.v1")
        self.assertIsNone(binding.fallback_reason)


if __name__ == "__main__":
    unittest.main()
