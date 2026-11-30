import tempfile
import unittest
from pathlib import Path

from template.evaluation.control.identity import (
    build_method_manifest,
    build_deployment_contract,
    build_provider_policies,
    decide_resume,
    IdentityError,
    materialize_distribution,
)
from template.evaluation.contracts.method_manifest import method_fingerprint
from template.evaluation.contracts.runtime_identity import runtime_policy_revision

ROOT = Path(__file__).resolve().parents[4]

HASH = "a" * 64
SAMPLE_HASH = "b" * 64


def environment(**overrides: str) -> dict[str, str]:
    values = {
        "CHAT_MODEL": "test-model",
        "ANSWER_JUDGE_MODEL": "test-qa-model",
        "EXTRACT_REASONING_EFFORT": "low",
        "EXTRACT_THINKING_ENABLED": "true",
        "ANSWER_JUDGE_REASONING_EFFORT": "high",
        "ANSWER_JUDGE_THINKING_ENABLED": "true",
        "CHAT_TOKEN_LIMIT_ENABLED": "false",
        "QUERY_REWRITE_ENABLED": "false",
        "ANSWER_MAX_TOKENS": "16384",
        "JUDGE_MAX_TOKENS": "4096",
        "EMBED_MODEL": "test-embedding",
        "EMBED_DIMENSION": "1024",
    }
    values.update(overrides)
    return values


def materialize_method_root(root: Path) -> None:
    files = {
        "evaluation/configs/method_sources.txt": "\n".join(
            (
                "evaluation/configs/longmemeval_0804.yml",
                "evaluation/metrics/mem0_longmemeval_prompt.py",
                "evaluation/contracts/qa_prompt_profiles.py",
                "evaluation/model_access/task_protocols.py",
                "evaluation/model_access/task_protocol_runner.py",
                "evaluation/model_access/dataset_protocols/longmemeval.py",
                "evaluation/model_access/dataset_protocols/locomo_refined.py",
                "evaluation/model_access/dataset_protocols/personamem.py",
                "evaluation/model_access/dataset_protocols/beam.py",
                "evaluation/model_access/dataset_protocols/qa_prompt_profiles.py",
                "evaluation/model_access/dataset_protocols/registry.py",
                "jiuwen_memory/construction/extractor_impl/llm_extractor.py",
                "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py",
            )
        )
        + "\n",
        "evaluation/configs/longmemeval_0804.yml": (
            "globals:\n"
            "  chunk_size: 1024\n"
            "  llm_base_url: http://127.0.0.1:1/v1\n"
            "  construction_llm_max_attempts: 4\n"
            "  qa_llm_max_attempts: 6\n"
            "  empty_output_max_attempts: 2\n"
            "  qa_llm_attempt_timeout_seconds: 600\n"
            "  embedding_max_attempts: 4\n"
            "  embedder_max_batch: 64\n"
        ),
        "evaluation/metrics/mem0_longmemeval_prompt.py": "ANSWER = 'answer'\n",
        "evaluation/contracts/qa_prompt_profiles.py": "PROFILE = 'prompt'\n",
        "evaluation/model_access/task_protocols.py": "REGISTRY = 'registry'\n",
        "evaluation/model_access/task_protocol_runner.py": "RUNNER = 'runner'\n",
        "evaluation/model_access/dataset_protocols/longmemeval.py": "PROMPT = 'lme'\n",
        "evaluation/model_access/dataset_protocols/locomo_refined.py": "PROMPT = 'locomo'\n",
        "evaluation/model_access/dataset_protocols/personamem.py": "PROMPT = 'persona'\n",
        "evaluation/model_access/dataset_protocols/beam.py": "PROMPT = 'beam'\n",
        "evaluation/model_access/dataset_protocols/qa_prompt_profiles.py": (
            "PROMPT = 'profiles'\n"
        ),
        "evaluation/model_access/dataset_protocols/registry.py": "REGISTRY = 'datasets'\n",
        "jiuwen_memory/construction/extractor_impl/llm_extractor.py": "PROMPT = 'extract'\n",
        "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py": (
            "PROMPT = 'query rewrite'\n"
        ),
    }
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


class MethodIdentityTests(unittest.TestCase):
    def test_jiuwen_protocol_uses_effective_retrieval_configuration(self):
        import yaml
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            path = root / "evaluation/configs/longmemeval_0804.yml"
            config = yaml.safe_load(path.read_text())
            config["globals"]["rerank_enabled"] = True
            config["retriever"] = {"default": {"params": {"recall_max": 400}}}
            path.write_text(yaml.safe_dump(config))
            evaluator = root / "evaluator.yml"
            evaluator.write_text(Path("template/evaluation/configs/evaluator.comparison.yml").read_text())
            env = environment(CANONICAL_EVALUATOR_CONFIG=str(evaluator))
            manifest = build_method_manifest(root, env, HASH, SAMPLE_HASH)
            self.assertIs(manifest.protocol.parameters["rerank"], True)
            self.assertEqual(manifest.protocol.parameters["recall_top_k"], 400)
            self.assertEqual(manifest.protocol.parameters["reported_cutoffs"], [100])
            self.assertEqual(manifest.protocol.parameters["answer_cutoffs"], [100])

    def test_native_sut_semantics_change_identity_but_endpoint_does_not(self):
        import yaml
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            config = yaml.safe_load(Path("template/evaluation/configs/sut.mnemotree.yml").read_text())
            path = root / "sut.yml"
            path.write_text(yaml.safe_dump(config))
            env = environment(CANONICAL_SUT_CONFIG=str(path))
            baseline = build_method_manifest(root, env, HASH, SAMPLE_HASH)
            config["runtime"]["base_url"] = "http://127.0.0.1:9999"
            path.write_text(yaml.safe_dump(config))
            moved = build_method_manifest(root, env, HASH, SAMPLE_HASH)
            self.assertEqual(method_fingerprint(baseline), method_fingerprint(moved))
            self.assertEqual(baseline.memory.memory_id, "mnemotree")
            self.assertEqual(baseline.protocol.parameters["recall_top_k"], 100)
            config["sut"]["semantic_config_sha256"] = "e" * 64
            path.write_text(yaml.safe_dump(config))
            changed = build_method_manifest(root, env, HASH, SAMPLE_HASH)
            self.assertNotEqual(method_fingerprint(baseline), method_fingerprint(changed))

    def test_empty_reasoning_is_explicit_and_changes_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            disabled = environment(
                EXTRACT_REASONING_EFFORT="",
                ANSWER_JUDGE_REASONING_EFFORT="",
            )
            manifest = build_method_manifest(root, disabled, HASH, SAMPLE_HASH)
            self.assertIsNone(manifest.chat_models["extract"].reasoning_effort)
            self.assertIsNone(manifest.chat_models["answer"].reasoning_effort)
            self.assertIsNone(manifest.chat_models["judge"].reasoning_effort)
            self.assertNotEqual(
                method_fingerprint(manifest),
                method_fingerprint(
                    build_method_manifest(root, environment(), HASH, SAMPLE_HASH)
                ),
            )

    def test_extract_source_id_normalization_changes_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            enabled = build_method_manifest(
                root,
                environment(EXTRACT_SOURCE_ID_NORMALIZATION="true"),
                HASH,
                SAMPLE_HASH,
            )
            disabled = build_method_manifest(
                root,
                environment(EXTRACT_SOURCE_ID_NORMALIZATION="false"),
                HASH,
                SAMPLE_HASH,
            )
            self.assertEqual(
                enabled.chat_models["extract"].parameters["source_id_normalization"],
                "stable-ordinal-v1",
            )
            self.assertEqual(
                disabled.chat_models["extract"].parameters["source_id_normalization"],
                "none",
            )
            self.assertNotEqual(
                method_fingerprint(enabled), method_fingerprint(disabled)
            )

    def test_qa_model_and_thinking_change_method_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            baseline = build_method_manifest(root, environment(), HASH, SAMPLE_HASH)
            changed_model = build_method_manifest(
                root,
                environment(ANSWER_JUDGE_MODEL="other-qa-model"),
                HASH,
                SAMPLE_HASH,
            )
            disabled = build_method_manifest(
                root,
                environment(
                    ANSWER_JUDGE_REASONING_EFFORT="",
                    ANSWER_JUDGE_THINKING_ENABLED="false",
                ),
                HASH,
                SAMPLE_HASH,
            )
            self.assertEqual(baseline.chat_models["extract"].model, "test-model")
            self.assertEqual(
                baseline.chat_models["answer"].model, "test-qa-model"
            )
            self.assertEqual(
                disabled.chat_models["judge"].parameters["thinking"], "disabled"
            )
            self.assertNotEqual(
                method_fingerprint(baseline), method_fingerprint(changed_model)
            )
            self.assertNotEqual(
                method_fingerprint(baseline), method_fingerprint(disabled)
            )

    def test_disabled_qa_thinking_rejects_reasoning_effort(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            with self.assertRaisesRegex(IdentityError, "must be empty"):
                build_method_manifest(
                    root,
                    environment(
                        ANSWER_JUDGE_REASONING_EFFORT="high",
                        ANSWER_JUDGE_THINKING_ENABLED="false",
                    ),
                    HASH,
                    SAMPLE_HASH,
                )

    def test_disabled_extract_thinking_changes_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            baseline = build_method_manifest(
                root, environment(), HASH, SAMPLE_HASH
            )
            disabled = build_method_manifest(
                root,
                environment(
                    EXTRACT_REASONING_EFFORT="",
                    EXTRACT_THINKING_ENABLED="false",
                ),
                HASH,
                SAMPLE_HASH,
            )
            self.assertEqual(
                disabled.chat_models["extract"].parameters["thinking"],
                "disabled",
            )
            self.assertNotEqual(
                method_fingerprint(baseline), method_fingerprint(disabled)
            )

    def test_disabled_extract_thinking_rejects_reasoning_effort(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            with self.assertRaisesRegex(IdentityError, "must be empty"):
                build_method_manifest(
                    root,
                    environment(
                        EXTRACT_REASONING_EFFORT="low",
                        EXTRACT_THINKING_ENABLED="false",
                    ),
                    HASH,
                    SAMPLE_HASH,
                )

    def test_query_rewrite_switch_changes_method_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            disabled = build_method_manifest(
                root, environment(QUERY_REWRITE_ENABLED="false"), HASH, SAMPLE_HASH
            )
            enabled = build_method_manifest(
                root, environment(QUERY_REWRITE_ENABLED="true"), HASH, SAMPLE_HASH
            )
            self.assertFalse(disabled.protocol.parameters["query_rewrite_enabled"])
            self.assertTrue(enabled.protocol.parameters["query_rewrite_enabled"])
            self.assertEqual(
                enabled.chat_models["query_rewrite"].reasoning_effort, "low"
            )
            self.assertNotEqual(method_fingerprint(disabled), method_fingerprint(enabled))

    def test_reasoning_and_prompt_change_fingerprint_but_disabled_token_values_do_not(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            baseline = method_fingerprint(
                build_method_manifest(root, environment(), HASH, SAMPLE_HASH)
            )
            changed_samples = method_fingerprint(
                build_method_manifest(root, environment(), HASH, "c" * 64)
            )
            self.assertNotEqual(baseline, changed_samples)
            changed_limit = method_fingerprint(
                build_method_manifest(
                    root,
                    environment(ANSWER_MAX_TOKENS="1", JUDGE_MAX_TOKENS="2"),
                    HASH,
                    SAMPLE_HASH,
                )
            )
            self.assertEqual(baseline, changed_limit)

            changed_reasoning = method_fingerprint(
                build_method_manifest(
                    root,
                    environment(ANSWER_JUDGE_REASONING_EFFORT="low"),
                    HASH,
                    SAMPLE_HASH,
                )
            )
            self.assertNotEqual(baseline, changed_reasoning)

            (root / "evaluation/configs/longmemeval_0804.yml").write_text(
                "globals:\n"
                "  chunk_size: 1024\n"
                "  llm_base_url: http://127.0.0.1:2/v1\n"
                "  construction_llm_max_attempts: 9\n"
                "  qa_llm_attempt_timeout_seconds: 30\n"
                "  embedding_max_attempts: 8\n"
                "  embedder_max_batch: 8\n",
                encoding="utf-8",
            )
            changed_runtime = method_fingerprint(
                build_method_manifest(root, environment(), HASH, SAMPLE_HASH)
            )
            self.assertEqual(baseline, changed_runtime)

            (root / "evaluation/model_access/dataset_protocols/longmemeval.py").write_text(
                "PROMPT = 'changed'\n", encoding="utf-8"
            )
            changed_prompt = method_fingerprint(
                build_method_manifest(root, environment(), HASH, SAMPLE_HASH)
            )
            self.assertNotEqual(baseline, changed_prompt)

    def test_distribution_ignores_runtime_files_and_detects_source_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "evaluation/core/runner.py"
            source.parent.mkdir(parents=True)
            source.write_text("VALUE = 1\n", encoding="utf-8")
            first = materialize_distribution(root)
            (root / "runtime_tools_nightly_lme500").mkdir()
            (root / "runtime_tools_nightly_lme500/run.env").write_text("RUN=1\n")
            (root / "runtime_tools_nightly_lme500/proxy.pid").write_text("1\n")
            self.assertEqual(first, materialize_distribution(root))
            source.write_text("VALUE = 2\n", encoding="utf-8")
            self.assertNotEqual(first, materialize_distribution(root))


class ProviderPolicyIdentityTests(unittest.TestCase):
    def test_embedding_cooldown_changes_only_embedding_policy_revision(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            llm_keys = root / "llm.keys"
            embedding_keys = root / "embedding.keys"
            llm_keys.write_text("llm-key\n", encoding="utf-8")
            embedding_keys.write_text("embedding-key\n", encoding="utf-8")
            base = environment(
                QA_CHAT_PORT="4100",
                BGE_PORT="4101",
                MEMORY_SUT_PORT="4102",
                CHAT_CONCURRENCY="20",
                CHAT_KEY_FILE=str(llm_keys),
                BGE_CONCURRENCY="128",
                BGE_RPM_LIMIT="2000",
                BGE_TPM_LIMIT="500000",
                EMBED_KEY_FILE=str(embedding_keys),
            )
            changed = {**base, "BGE_RATE_LIMIT_COOLDOWN_SECONDS": "45"}

            method_config = root / "evaluation/configs/longmemeval_0804.yml"
            base_policies = build_provider_policies(base, method_config)
            changed_policies = build_provider_policies(changed, method_config)
            self.assertEqual(
                runtime_policy_revision(base_policies["llm"]),
                runtime_policy_revision(changed_policies["llm"]),
            )
            self.assertNotEqual(
                runtime_policy_revision(base_policies["embedding"]),
                runtime_policy_revision(changed_policies["embedding"]),
            )

            self.assertEqual(
                method_fingerprint(
                    build_method_manifest(root, base, HASH, SAMPLE_HASH)
                ),
                method_fingerprint(
                    build_method_manifest(root, changed, HASH, SAMPLE_HASH)
                ),
            )
            contract_path = ROOT / "template/evaluation/configs/deployment_contract.json"
            self.assertEqual(
                build_deployment_contract(contract_path, base),
                build_deployment_contract(contract_path, changed),
            )

    def test_business_attempts_come_from_stage_method_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            llm_keys = root / "llm.keys"
            embedding_keys = root / "embedding.keys"
            llm_keys.write_text("llm-key\n", encoding="utf-8")
            embedding_keys.write_text("embedding-key\n", encoding="utf-8")
            env = environment(
                CHAT_CONCURRENCY="20",
                CHAT_KEY_FILE=str(llm_keys),
                BGE_CONCURRENCY="128",
                BGE_RPM_LIMIT="2000",
                BGE_TPM_LIMIT="500000",
                EMBED_KEY_FILE=str(embedding_keys),
            )
            method_config = root / "evaluation/configs/longmemeval_0804.yml"
            policies = build_provider_policies(env, method_config)
            self.assertEqual(
                policies["llm"].business_attempts["extract"],
                {"max_attempts": 4, "empty_output_max_attempts": 2},
            )
            self.assertEqual(
                policies["llm"].business_attempts["answer"],
                {"max_attempts": 6, "empty_output_max_attempts": 2},
            )
            self.assertEqual(
                policies["embedding"].business_attempts,
                {"embedding": {"max_attempts": 4, "empty_output_max_attempts": 1}},
            )

    def test_cache_policy_changes_only_llm_runtime_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            materialize_method_root(root)
            llm_keys = root / "llm.keys"
            embedding_keys = root / "embedding.keys"
            llm_keys.write_text("llm-key\n", encoding="utf-8")
            embedding_keys.write_text("embedding-key\n", encoding="utf-8")
            base = environment(
                QA_CHAT_PORT="4100",
                BGE_PORT="4101",
                MEMORY_SUT_PORT="4102",
                CHAT_CONCURRENCY="20",
                CHAT_KEY_FILE=str(llm_keys),
                BGE_CONCURRENCY="128",
                BGE_RPM_LIMIT="2000",
                BGE_TPM_LIMIT="500000",
                EMBED_KEY_FILE=str(embedding_keys),
                LLM_CACHE_MODE="read-write",
                LLM_CACHE_READER_CONNECTIONS="2",
            )
            changed = {**base, "LLM_CACHE_READER_CONNECTIONS": "4"}

            method_config = root / "evaluation/configs/longmemeval_0804.yml"
            base_policies = build_provider_policies(base, method_config)
            changed_policies = build_provider_policies(changed, method_config)
            self.assertNotEqual(
                runtime_policy_revision(base_policies["llm"]),
                runtime_policy_revision(changed_policies["llm"]),
            )
            self.assertEqual(
                runtime_policy_revision(base_policies["embedding"]),
                runtime_policy_revision(changed_policies["embedding"]),
            )
            self.assertEqual(
                method_fingerprint(
                    build_method_manifest(root, base, HASH, SAMPLE_HASH)
                ),
                method_fingerprint(
                    build_method_manifest(root, changed, HASH, SAMPLE_HASH)
                ),
            )


class ResumeDecisionTests(unittest.TestCase):
    candidate = {
        "method_fingerprint": "a" * 64,
        "runtime_deployment_id": "b" * 64,
    }

    def state(self, **overrides):
        value = {
            "status": "failed",
            "method_fingerprint": "a" * 64,
            "runtime_deployment_id": "b" * 64,
            "run_id": "20261023_nightly_r1",
            "attempt_id": 1,
        }
        value.update(overrides)
        return value

    def test_resume_matrix(self) -> None:
        self.assertEqual(decide_resume(None, self.candidate).action, "new_run")
        self.assertEqual(
            decide_resume(self.state(), self.candidate).action, "resume"
        )
        self.assertEqual(
            decide_resume(
                self.state(runtime_deployment_id="c" * 64), self.candidate
            ).action,
            "new_attempt",
        )
        self.assertEqual(
            decide_resume(
                self.state(method_fingerprint="d" * 64), self.candidate
            ).action,
            "new_run",
        )
        self.assertEqual(
            decide_resume(self.state(status="running"), self.candidate).action,
            "refuse_running",
        )
        self.assertEqual(
            decide_resume(self.state(status="complete"), self.candidate).action,
            "refuse_complete",
        )

    def test_old_state_is_not_guessed(self) -> None:
        decision = decide_resume({"status": "failed"}, self.candidate)
        self.assertEqual(decision.action, "new_run")
        self.assertIn("lacks Phase 1 identity", decision.reason)


if __name__ == "__main__":
    unittest.main()
