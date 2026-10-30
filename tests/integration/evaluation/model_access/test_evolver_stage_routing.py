import unittest
from unittest import mock

from jiuwen_memory.common.type_def import (
    DedupDecision,
    MemoryUnit,
    Segment,
)

from template.evaluation.model_access.evolver_adapter import (
    EvaluationEvolver,
    StageRoutingLLM,
)


class RecordingLLM:
    def __init__(self, stage: str, response: str = "") -> None:
        self.stage = stage
        self.response = response
        self.calls = 0

    def plugin_type(self):
        return "llm"

    def health(self) -> None:
        return None

    def chat(self, messages, **options):
        self.calls += 1
        if self.stage == "dedup.batch":
            raise RuntimeError("batch unavailable")
        return self.response


class EvolverStageRoutingTests(unittest.TestCase):
    def test_registered_llm_builder_uses_call_policy(self) -> None:
        from template.evaluation.model_access.common_call import CallPolicy
        from template.evaluation.model_access import sut_integration

        class Config:
            values = {
                "stage": "extract",
                "llm_model": "test-model",
                "llm_base_url": "http://127.0.0.1:1/v1",
                "llm_api_key": "test-token",
            }

            def get(self, name, default=None):
                return self.values.get(name, default)

        with mock.patch.object(sut_integration, "LLMAdapter") as adapter:
            sut_integration._build_llm(Config())

        policy = adapter.call_args.kwargs["policy"]
        self.assertIsInstance(policy, CallPolicy)
        self.assertIs(adapter.call_args.kwargs["thinking_enabled"], True)

    def test_registered_llm_builder_passes_disabled_thinking(self) -> None:
        from template.evaluation.model_access import sut_integration

        class Config:
            values = {
                "stage": "extract",
                "llm_model": "Qwen3.8-Flash",
                "llm_base_url": "http://127.0.0.1:1/v1",
                "llm_api_key": "test-token",
                "llm_thinking_enabled": "false",
            }

            def get(self, name, default=None):
                return self.values.get(name, default)

        with mock.patch.object(sut_integration, "LLMAdapter") as adapter:
            sut_integration._build_llm(Config())

        self.assertIs(adapter.call_args.kwargs["thinking_enabled"], False)

    def test_batch_failure_falls_back_to_single_dedup_stage(self) -> None:
        single = RecordingLLM(
            "dedup.single",
            response='{"decision": "noop", "reason": "duplicate"}',
        )
        batch = RecordingLLM("dedup.batch")
        merge = RecordingLLM("merge")
        evolver = object.__new__(EvaluationEvolver)
        evolver._dedup_single_stage_llm = single
        evolver._dedup_batch_stage_llm = batch
        evolver._merge_stage_llm = merge
        evolver._llm = StageRoutingLLM(single, batch, merge)
        evolver._dedup_high_similarity = 0.9
        candidate = MemoryUnit(
            id="candidate-1",
            segments=[Segment(content="candidate content")],
        )

        decisions = evolver._llm_dedup_decide_batch([(candidate, [])])

        self.assertEqual(decisions[candidate.id], DedupDecision.NOOP)
        self.assertEqual(batch.calls, 1)
        self.assertEqual(single.calls, 1)
        with self.assertRaisesRegex(RuntimeError, "stage was not set"):
            evolver._llm.chat([])


if __name__ == "__main__":
    unittest.main()
