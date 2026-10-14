import ast
import hashlib
from pathlib import Path
import unittest


class LatestPackageLayoutTests(unittest.TestCase):
    def test_e2e_runner_imports_public_jiuwen_memory_config(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (root / "template/evaluation/scripts/run_e2e_eval.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('import_module("jiuwen_memory.config.config")', source)
        self.assertNotIn('import_module("config.config")', source)

    def test_harness_bridges_legacy_and_current_security_api(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (root / "template/evaluation/core/harness.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("legacy_request_context", source)
        self.assertIn("def _security_kwargs", source)
        self.assertIn('if "security" not in signature(method).parameters', source)

    def test_gitcode91p8_answer_prompt_keeps_rrf_formatter_order(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (
            root / "template/evaluation/metrics/mem0_longmemeval_prompt.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        prompt = next(
            node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "ANSWER_GENERATION_PROMPT"
                for target in node.targets
            )
        )
        self.assertEqual(
            hashlib.sha256(prompt.encode()).hexdigest(),
            "59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf",
        )
        formatter = source[source.index("def get_answer_generation_prompt(") :]
        self.assertIn("for result in search_results:", formatter)
        self.assertNotIn("sort_search_results_newest_first(search_results)", formatter)

    def test_completed_results_publish_only_after_final_gate(self) -> None:
        root = Path(__file__).resolve().parents[1]
        finalize = (root / "template/runtime_tools/finalize.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('touch "$EXP/EXPERIMENT_COMPLETE"', finalize)
        self.assertIn('publish_completed_result.sh" "$EXP"', finalize)
        self.assertLess(
            finalize.index('touch "$EXP/EXPERIMENT_COMPLETE"'),
            finalize.index('publish_completed_result.sh" "$EXP"'),
        )

    def test_archive_contains_exact_memory_unit_exports(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (
            root / "template/runtime_tools/package_completed_run.py"
        ).read_text(encoding="utf-8")
        self.assertIn('"pre_dedup_candidates.jsonl.gz"', source)
        self.assertIn('"persisted_memory_units.jsonl.gz"', source)
        self.assertIn('"retrieval_audit.jsonl.gz"', source)


if __name__ == "__main__":
    unittest.main()
