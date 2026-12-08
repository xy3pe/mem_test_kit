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

    def test_resolve_stage_llm_refuses_silent_echo_fallback_and_uses_stage_instances(self) -> None:
        from jiuwen_memory.common.errors import ValidationError
        from jiuwen_memory.common.llm.base import LlmProducer
        from jiuwen_memory.config import Config
        from jiuwen_memory.config.context import ComponentConfig
        from template.evaluation.model_access import sut_integration  # noqa: F401
        from template.evaluation.model_access.evolver_adapter import _resolve_stage_llm

        def _evolver_cfg(ctx):
            raw = ctx.lookup("evolver", "default")
            return ComponentConfig(raw.params, ctx, target=raw.target, name="default")

        # 1) Native config with only `llm: default` + stage instances in llm namespace must bind
        #    dedup/dedup_batch/merge instead of falling back to EchoLLM.
        ctx = Config.from_dict(
            {
                "globals": {
                    "llm_model": "test-model",
                    "llm_base_url": "http://127.0.0.1:1/v1",
                    "llm_api_key": "test-key",
                },
                "llm": {
                    "default": {"target": "evaluation_llm", "params": {"stage": "extract"}},
                    "dedup": {"target": "evaluation_llm", "params": {"stage": "dedup.single"}},
                    "dedup_batch": {"target": "evaluation_llm", "params": {"stage": "dedup.batch"}},
                    "merge": {"target": "evaluation_llm", "params": {"stage": "merge"}},
                },
                "evolver": {
                    "default": {"target": "orchestrating_evaluation", "params": {"llm": "default"}},
                },
            }
        ).context()
        evolver_cfg = _evolver_cfg(ctx)
        single = _resolve_stage_llm(evolver_cfg, "dedup_single_llm", "dedup")
        batch = _resolve_stage_llm(evolver_cfg, "dedup_batch_llm", "dedup_batch")
        merge = _resolve_stage_llm(evolver_cfg, "merge_llm", "merge")
        self.assertNotEqual(type(single).__name__, "EchoLLM")
        self.assertNotEqual(type(batch).__name__, "EchoLLM")
        self.assertNotEqual(type(merge).__name__, "EchoLLM")
        self.assertEqual(single.stage, "dedup.single")
        self.assertEqual(batch.stage, "dedup.batch")
        self.assertEqual(merge.stage, "merge")

        # 2) Missing both explicit stage params, `llm`, and stage instances must raise ValidationError
        #    rather than silently constructing EchoLLM.
        empty_ctx = Config.from_dict(
            {
                "evolver": {
                    "default": {"target": "orchestrating_evaluation", "params": {}},
                },
            }
        ).context()
        empty_cfg = _evolver_cfg(empty_ctx)
        with self.assertRaisesRegex(ValidationError, "refusing silent fallback to 'echo'"):
            _resolve_stage_llm(empty_cfg, "dedup_single_llm", "dedup")

        # 3) Custom named LLM on `evolver.params.llm` is respected without clobbering.
        custom_ctx = Config.from_dict(
            {
                "globals": {
                    "llm_model": "test-model",
                    "llm_base_url": "http://127.0.0.1:1/v1",
                    "llm_api_key": "test-key",
                },
                "llm": {
                    "default": {"target": "evaluation_llm", "params": {"stage": "extract"}},
                    "dedup": {"target": "evaluation_llm", "params": {"stage": "dedup.single"}},
                    "custom_evo": {"target": "evaluation_llm", "params": {"stage": "extract", "llm_model": "custom-m"}},
                },
                "evolver": {
                    "default": {"target": "orchestrating_evaluation", "params": {"llm": "custom_evo"}},
                },
            }
        ).context()
        custom_cfg = _evolver_cfg(custom_ctx)
        resolved = _resolve_stage_llm(custom_cfg, "dedup_single_llm", "dedup")
        self.assertEqual(resolved._model, "custom-m")  # pylint: disable=protected-access

        # 4) Defensive guard: if a non-echo binding unexpectedly resolves to EchoLLM, fail closed.
        class EchoLLM:
            pass

        with mock.patch.object(LlmProducer, "build_named", return_value=EchoLLM()):
            with self.assertRaisesRegex(ValidationError, "EchoLLM unexpectedly"):
                _resolve_stage_llm(evolver_cfg, "dedup_single_llm", "dedup")


if __name__ == "__main__":
    unittest.main()
