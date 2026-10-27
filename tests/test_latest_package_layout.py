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

    def test_sut_adapter_uses_current_security_api(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (root / "template/evaluation/sut/harness.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("from jiuwen_memory.common.security import internal_context", source)
        self.assertIn("DevAuthenticator(actor=identity)", source)
        self.assertNotIn("legacy_request_context", source)
        self.assertIn("def security_kwargs", source)
        self.assertIn('if "security" not in signature(method).parameters', source)
        self.assertIn("from jiuwen_memory.api import assemble", source)
        self.assertNotIn("memory_api_impl import build_kernel", source)

    def test_construction_llm_attempt_keys_match_current_sut(self) -> None:
        root = Path(__file__).resolve().parents[1]
        config = (
            root / "template/evaluation/configs/longmemeval_0804.yml"
        ).read_text(encoding="utf-8")
        for component in ("extractor", "abstractor", "associator", "classifier"):
            self.assertNotIn(f"{component}_retry_max:", config)
            self.assertIn(f"{component}_max_attempts: 1", config)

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
        control = (root / "template/evaluation/control/finalize.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("scheduler finalize", finalize)
        self.assertIn("evaluation.scripts.evalctl", finalize)
        self.assertIn('(exp / "EXPERIMENT_COMPLETE").touch()', control)
        self.assertIn('str(publish_script), str(exp)', control)
        self.assertLess(
            control.index('(exp / "EXPERIMENT_COMPLETE").touch()'),
            control.index('str(publish_script), str(exp)'),
        )

    def test_archive_contains_exact_memory_unit_exports(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (
            root / "template/runtime_tools/package_completed_run.py"
        ).read_text(encoding="utf-8")
        self.assertIn('"pre_dedup_candidates.jsonl.gz"', source)
        self.assertIn('"persisted_memory_units.jsonl.gz"', source)
        self.assertIn('"retrieval_audit.jsonl.gz"', source)

    def test_method_source_allowlist_tracks_current_evaluation_modules(self) -> None:
        root = Path(__file__).resolve().parents[1]
        sources = (
            root / "template/evaluation/configs/method_sources.txt"
        ).read_text(encoding="utf-8").splitlines()
        self.assertIn("evaluation/sut/harness.py", sources)
        self.assertIn("evaluation/sut/no_source.py", sources)
        self.assertNotIn("evaluation/core/no_source.py", sources)
        for relative in sources:
            if relative.startswith("evaluation/"):
                self.assertTrue((root / "template" / relative).is_file(), relative)

    def test_redis_aof_is_durable_outside_run_runtime(self) -> None:
        root = Path(__file__).resolve().parents[1]
        launch = (root / "template/runtime_tools/launch.sh").read_text(
            encoding="utf-8"
        )
        config = (root / "config.env.example").read_text(encoding="utf-8")
        self.assertIn('REDIS_DATA_DIR=$CACHE_ROOT/memory-store/redis-aof', config)
        self.assertIn('--dir "$REDIS_DATA_DIR"', launch)
        self.assertIn('--appendonly "$REDIS_APPENDONLY"', launch)
        self.assertIn("--appendfsync everysec", launch)
        self.assertNotIn('$EXP/runtime/redis-data', launch)


if __name__ == "__main__":
    unittest.main()
