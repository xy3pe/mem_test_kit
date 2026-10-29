from __future__ import annotations

import ast
import hashlib
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]


def assigned_string(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return node.value.value
    raise AssertionError(f"missing string assignment {name} in {path}")


class Hybrid91p8ContractTests(unittest.TestCase):
    def test_selected_prompt_and_generation_values_are_frozen(self) -> None:
        prompt_path = ROOT / "template/evaluation/metrics/mem0_longmemeval_prompt.py"
        answer_prompt = assigned_string(prompt_path, "ANSWER_GENERATION_PROMPT")
        judge_prompt = assigned_string(prompt_path, "JUDGE_PROMPT")
        self.assertEqual(
            hashlib.sha256(answer_prompt.encode()).hexdigest(),
            "59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf",
        )
        self.assertEqual(
            hashlib.sha256(judge_prompt.encode()).hexdigest(),
            "c4dc2f6e34e92f9958b62222a0ed520b3ce80dede68bba164dc7961c27dae515",
        )
        worker = (ROOT / "template/evaluation/scripts/scheduler_worker.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"--answer-temperature",', worker)
        self.assertIn('"--judge-max-tokens",', worker)
        self.assertIn('"--answer-cutoffs",', worker)
        self.assertIn('"longmemeval",', worker)
        self.assertNotIn("--oracle-sessions", worker)

    def test_long_turn_fidelity_and_source_contract_are_explicit(self) -> None:
        adapter = (
            ROOT / "template/evaluation/benchmark/longmemeval_adapter.py"
        ).read_text(encoding="utf-8")
        no_source = (ROOT / "template/evaluation/sut/no_source.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('LONG_TURN_CONTEXT_KEY = "longmemeval_sentence_context"', adapter)
        self.assertIn("dialogue_turn_max_chars: int = 4096", adapter)
        self.assertIn("_sentence_fallback_groups", adapter)
        self.assertIn('"retain_source": "false"', adapter)
        self.assertNotIn('metadata["extraction_fidelity_mode"] = "true"', adapter)
        self.assertIn('unit.source_ref = None', no_source)
        self.assertIn('unit.system_metadata.pop("evidence", None)', no_source)
        self.assertIn("MESSAGES_KEY_PREFIX", no_source)

    def test_old_nightly_speed_profile_remains_the_base(self) -> None:
        launch = (ROOT / "template/runtime_tools/launch.sh").read_text(
            encoding="utf-8"
        )
        config = (ROOT / "config.env.example").read_text(encoding="utf-8")
        self.assertIn("scheduler enqueue", launch)
        self.assertIn("scheduler_worker.py", launch)
        self.assertIn(
            'EVAL_CONFIG="$REPO/evaluation/configs/longmemeval_0804.yml"',
            launch,
        )
        self.assertEqual(launch.count('--config "$EVAL_CONFIG"'), 2)
        self.assertNotIn('--config "$CONFIG"', launch)
        for export in (
            'export API_BASE="http://127.0.0.1:${QA_CHAT_PORT}/v1"',
            'export JUDGE_BASE_URL="$API_BASE"',
            'export EMBED_BASE_URL="http://127.0.0.1:${BGE_PORT}/v1"',
            "export EXTRACT_REASONING_EFFORT",
            "export ANSWER_JUDGE_REASONING_EFFORT",
            "export ANSWER_JUDGE_THINKING_ENABLED",
        ):
            self.assertIn(export, launch)
        self.assertIn("echo reported_cutoffs=10,20,50", launch)
        self.assertIn(
            '|| "$ANSWER_JUDGE_THINKING_ENABLED" == false ]]; then',
            launch,
        )
        self.assertIn("echo answer_call_order=50,10,20", launch)
        self.assertIn("ANSWER_MAX_TOKENS=16384", config)
        self.assertIn("ANSWER_JUDGE_MODEL=", config)
        self.assertIn("ANSWER_JUDGE_THINKING_ENABLED=true", config)
        self.assertIn("QUERY_REWRITE_ENABLED=false", config)
        self.assertIn("JUDGE_MAX_TOKENS=4096", config)
        method_config = (
            ROOT / "template/evaluation/configs/longmemeval_0804.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("params: {stage: query_rewrite}", method_config)
        self.assertIn(
            'rewrite_enabled: "${QUERY_REWRITE_ENABLED:-false}"', method_config
        )
        self.assertIn(
            "FORMAL_BASE_COMMIT=e685df616bbe729335da3a357568c6347b036545",
            config,
        )
        self.assertIn("layers_index_enabled: false", method_config)
        self.assertIn("WORKERS <= 40", launch)
        self.assertIn("SCHEDULER_MAX_WORKERS=40", config)
        self.assertIn("CHAT_CONCURRENCY=40", config)
        self.assertIn("CHAT_RPM_LIMIT=60", config)
        self.assertIn("aggregate admission ceiling of 240 RPM", config)
        start = (ROOT / "start_nightly.sh").read_text(encoding="utf-8")
        self.assertIn("EXPECTED_S_CLEANED_SHA256", start)
        self.assertIn('cp "$DATASET_SOURCE"', start)
        self.assertIn("frozen LongMemEval-S-cleaned hash mismatch", start)


if __name__ == "__main__":
    unittest.main()
