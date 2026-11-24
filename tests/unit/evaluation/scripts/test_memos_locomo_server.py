from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import types
import unittest

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from template.evaluation.scripts import memos_locomo_server


class ServerEnvironmentTests(unittest.TestCase):
    def test_full_defaults_use_server_gateway_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            environment = memos_locomo_server.build_server_environment(
                {
                    "OUTPUT_DIR": temporary,
                    "RUN_TAG": "trial-1",
                    "MEMOS_URL": "http://127.0.0.1:8000",
                }
            )

        self.assertTrue(
            environment["LOCOMO_SERVER_SCRIPT"].endswith(
                "locomo/test_locomo_gateway_v1.py"
            )
        )
        self.assertTrue(
            environment["LOCOMO_GATEWAY_CONFIG"].endswith(
                "locomo/config.locomo_gateway.yml"
            )
        )
        self.assertEqual(environment["MODEL_NAME"], "GLM-5.2")
        self.assertEqual(environment["LLM_MODEL"], "GLM-5.2")
        self.assertEqual(environment["LOCOMO_LLM_MODEL"], "GLM-5.2")
        self.assertEqual(environment["EMBED_MODEL_NAME"], "BAAI/bge-m3")
        self.assertEqual(environment["LOCOMO_EMBED_MODEL"], "BAAI/bge-m3")
        self.assertEqual(environment["CONCURRENCY"], "10")
        self.assertEqual(environment["MAX_TURNS"], "0")
        self.assertEqual(environment["MAX_SESSIONS"], "0")
        self.assertEqual(environment["MAX_QA"], "0")
        self.assertEqual(environment["CUTOFFS"], "10,20,50,100,200")
        self.assertEqual(environment["RECALL_TOP_K"], "200")
        self.assertEqual(environment["EXTRACT_REASONING_EFFORT"], "")
        self.assertEqual(environment["EXTRACT_THINKING_ENABLED"], "false")
        self.assertEqual(environment["ANSWER_JUDGE_REASONING_EFFORT"], "")
        self.assertEqual(environment["ANSWER_JUDGE_THINKING_ENABLED"], "false")
        self.assertEqual(environment["RAW_FALLBACK"], "0")
        self.assertEqual(environment["DATE_PREFIX"], "0")
        self.assertEqual(environment["MEMOS_SEARCH_MODE"], "fast")

    def test_explicit_search_mode_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            environment = memos_locomo_server.build_server_environment(
                {
                    "OUTPUT_DIR": temporary,
                    "RUN_TAG": "trial-1",
                    "MEMOS_URL": "http://127.0.0.1:8000",
                    "MEMOS_SEARCH_MODE": "fine",
                }
            )

        self.assertEqual(environment["MEMOS_SEARCH_MODE"], "fine")

    def test_more_than_twenty_concurrency_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "between 1 and 20"):
                memos_locomo_server.build_server_environment(
                    {
                        "OUTPUT_DIR": temporary,
                        "RUN_TAG": "trial-1",
                        "MEMOS_URL": "http://127.0.0.1:8000",
                        "CONCURRENCY": "21",
                    }
                )

    def test_full_history_requirement_rejects_turn_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "MAX_TURNS=5"):
                memos_locomo_server.build_server_environment(
                    {
                        "OUTPUT_DIR": temporary,
                        "RUN_TAG": "trial-1",
                        "MEMOS_URL": "http://127.0.0.1:8000",
                        "MEMOS_FULL_HISTORY_REQUIRED": "1",
                        "MAX_TURNS": "5",
                    }
                )


    def test_effective_server_config_requires_fixed_models(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.yml"
            config.write_text(
                "profile: local\n"
                "memory_api:\n"
                "  globals:\n"
                "    llm_model: \"${LOCOMO_LLM_MODEL:-glm-5.3}\"\n"
                "    llm_reasoning_effort: \"\"\n"
                "    llm_thinking_enabled: \"false\"\n"
                "    embedder_model: \"${LOCOMO_EMBED_MODEL:-bge-m3}\"\n",
                encoding="utf-8",
            )
            environment = {
                "OUTPUT_DIR": str(root / "run"),
                "RUN_TAG": "trial-1",
                "MEMOS_URL": "http://127.0.0.1:8000",
                "LOCOMO_GATEWAY_CONFIG": str(config),
            }
            actual = memos_locomo_server.validate_effective_models(environment)
            self.assertEqual(
                actual,
                {
                    "llm_model": "GLM-5.2",
                    "embedding_model": "BAAI/bge-m3",
                    "extract_thinking_enabled": False,
                    "extract_reasoning_effort": None,
                },
            )

            config.write_text(
                "profile: local\n"
                "memory_api:\n"
                "  globals:\n"
                "    llm_model: glm-wrong\n"
                "    llm_reasoning_effort: \"\"\n"
                "    llm_thinking_enabled: \"false\"\n"
                "    embedder_model: BAAI/bge-m3\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "effective configuration"):
                memos_locomo_server.validate_effective_models(environment)


class ServerFileVerificationTests(unittest.TestCase):
    def test_server_hash_contract_covers_gateway_entry_runner_and_prompts(self) -> None:
        self.assertEqual(
            memos_locomo_server.SERVER_FILE_SHA256,
            {
                "evaluation/model_access/common_call.py": (
                    "630cb93cca3d1d7e7fc30634d78c883436cb572f9f13b83f00d4239542565b90"
                ),
                "evaluation/model_access/locomo_qa.py": (
                    "d254eb170114acaa0f3b917d35b2cd19c4b12a477c87d74d6d4119be2eb74689"
                ),
                "evaluation/model_access/llm_adapter.py": (
                    "29ecccaad57b7cd2173a99d8d497c18d635d6d1ed4532486822734f45f198410"
                ),
                "evaluation/model_access/llm_stage.py": (
                    "241a46e974f83e3c99733434bc65956bcca90050ea37b363c5dcae0e2e6ba434"
                ),
                "gateway/cache_profiles.py": (
                    "ad881591c66021541018b9f6b918299696fe2842460e50742d4a7f0136c6fd06"
                ),
                "gateway/config.py": (
                    "bee7ac7c4b98c31209eb0a275c121fbec14f2a35e46f374183a0bd1f50332b30"
                ),
                "gateway/runtime.py": (
                    "744f5d798a1810a6d99ce020234266bba1bd0eca23955cfa2ea2a8d45fa7d8fe"
                ),
                "gateway/shared.py": (
                    "420267f378b387bab2344d236e5ed6f17feeed14086fccfd44d272448b03be3a"
                ),
                "gateway/uuid_normalization.py": (
                    "5b9a09a53a6fc41ebbb09fc708989cab2d7922dcf8b63b61d41fb3438c9cfd9c"
                ),
                "locomo/test_locomo_gateway_v1.py": (
                    "cfc4cb7c03af84956b7f96bbccba7dc1e42b154dc54d15db2a5cc03a048b816a"
                ),
                "locomo/test_locomo_v5.py": (
                    "164ede8a43c96fc8447769ec16ddce731a294f8ad0ea240abb99c45f503fa417"
                ),
                "locomo/config.locomo_gateway.yml": (
                    "469ec1755ed849241442790fdea9da2fd2e129fdcecfeb587289c4a381424732"
                ),
                "locomo/runner.py": (
                    "9a9ca6e1b562278a49aaf771e53ba92c2a0e0bf388bbbfc846e799b36325619c"
                ),
                "locomo/gateway_runtime.py": (
                    "72cd542b60942179a0279d42ded59a0486769d58ccd24732215f28fc089a3a72"
                ),
                "locomo/prompts.py": (
                    "163327b67f771e88ee43defb7347cc9fdfad50dc4743690553d6f42044ef1066"
                ),
            },
        )

    def test_verify_server_files_accepts_exact_content_and_rejects_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            expected = {}
            for relative in memos_locomo_server.SERVER_FILE_SHA256:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(relative, encoding="utf-8")
                expected[relative] = hashlib.sha256(path.read_bytes()).hexdigest()

            with mock.patch.object(
                memos_locomo_server,
                "SERVER_FILE_SHA256",
                expected,
            ):
                self.assertEqual(
                    memos_locomo_server.verify_server_files(root),
                    expected,
                )
                (root / "locomo/prompts.py").write_text(
                    "drifted", encoding="utf-8"
                )
                with self.assertRaisesRegex(ValueError, "hash mismatch"):
                    memos_locomo_server.verify_server_files(root)


class AdapterInstallationTests(unittest.TestCase):
    def test_replaces_only_base_assemble(self) -> None:
        original_assemble = lambda *, config: "old"
        original_main = lambda: 7
        original_llm = object()
        base = SimpleNamespace(
            assemble=original_assemble,
            OpenAILLM=original_llm,
        )
        gateway = SimpleNamespace(base=base, main=original_main)
        api = mock.Mock()

        bridge = memos_locomo_server.install_server_adapter(
            gateway,
            api=api,
            scope_tag="trial-1",
        )

        self.assertIsInstance(bridge, memos_locomo_server.MemOSLoCoMoBridge)
        self.assertIs(gateway.main, original_main)
        self.assertIs(base.OpenAILLM, original_llm)
        self.assertIs(base.assemble(config=object()), bridge)


class GatewayChainSimulationTests(unittest.TestCase):
    def test_run_calls_server_gateway_main_with_memos_assemble(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "run"
            data_path = root / "locomo10.json"
            data_path.write_text(
                json.dumps(
                    [
                        {
                            "conversation": {
                                "session_1": [{"text": "hello"}],
                            },
                            "qa": [],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            seen: dict[str, object] = {}
            base = SimpleNamespace(
                assemble=lambda *, config: "server-memory",
                OpenAILLM=object(),
            )

            def fake_main() -> int:
                seen["bridge"] = base.assemble(config=object())
                (output / "gateway_run_summary.json").write_text(
                    "{}\n",
                    encoding="utf-8",
                )
                (output / "test_metrics_v5.json").write_text(
                    json.dumps(
                        {
                            "overall": {
                                "search": {"elapsed_seconds": 2.0},
                                "generate": {"total_tokens": 30},
                                "validate": {"total_tokens": 20},
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                (output / "test_result_v5.json").write_text(
                    json.dumps({"conversation_id": 0})
                    + "\n"
                    + json.dumps(
                        {
                            "overall_by_cutoff": {
                                "top_100": {
                                    "accuracy": {"overall": 0.75},
                                    "n_qa": 4,
                                }
                            }
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (output / "run_meta.json").write_text(
                    json.dumps(
                        {
                            "run_tag": "trial-1",
                            "effective": {"SCOPE_TAG": "trial-1"},
                            "gateway": {
                                "business_audit": {"stages": {"answer": 1}},
                                "gateway_stage_metrics": {
                                    "status": "available",
                                    "phases": {
                                        "memory_build": {
                                            "upstream_usage": {
                                                "total_tokens": 100
                                            }
                                        },
                                        "memory_qa": {
                                            "upstream_usage": {
                                                "total_tokens": 50
                                            }
                                        },
                                    },
                                },
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return 0

            gateway = SimpleNamespace(base=base, main=fake_main)
            environment = {
                "OUTPUT_DIR": str(output),
                "RUN_TAG": "trial-1",
                "SCOPE_TAG": "trial-1",
                "MEMOS_URL": "http://127.0.0.1:8000",
                "LOCOMO_SERVER_ROOT": str(root),
                "MEMOS_FULL_HISTORY_REQUIRED": "0",
            }
            with (
                mock.patch.object(
                    memos_locomo_server,
                    "load_server_module",
                    return_value=gateway,
                ),
                mock.patch.object(
                    memos_locomo_server,
                    "preflight",
                    return_value={
                        "status": "preflight_passed",
                        "server_file_hashes": memos_locomo_server.SERVER_FILE_SHA256,
                        "data_file": str(data_path),
                    },
                ),
                mock.patch.object(memos_locomo_server, "MemOSAPI"),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                result = memos_locomo_server.run(environment)

            metadata = json.loads(
                (output / "memos_run_meta.json").read_text(encoding="utf-8")
            )
            evaluation = json.loads(
                (output / "memos_evaluation_summary.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(result, 0)
        self.assertIsInstance(
            seen["bridge"],
            memos_locomo_server.MemOSLoCoMoBridge,
        )
        self.assertTrue(
            metadata["server_script"].endswith("test_locomo_gateway_v1.py")
        )
        self.assertTrue(metadata["base_script"].endswith("test_locomo_v5.py"))
        self.assertTrue(metadata["gateway_metrics_collected"])
        self.assertEqual(metadata["max_turns"], 0)
        self.assertFalse(metadata["full_history_required"])
        self.assertEqual(metadata["history_coverage"]["expected_writes"], 1)
        self.assertIsNone(metadata["failure"])
        self.assertIsNone(metadata["evaluation_summary_error"])
        self.assertEqual(
            evaluation["accuracy_by_cutoff"]["top_100"]["n_qa"],
            4,
        )
        self.assertEqual(
            evaluation["tokens"]["memory_build"]["upstream_usage"][
                "total_tokens"
            ],
            100,
        )
        self.assertEqual(metadata["llm_model"], "GLM-5.2")
        self.assertFalse(metadata["extract_thinking_enabled"])
        self.assertFalse(metadata["answer_judge_thinking_enabled"])
        self.assertIsNone(metadata["answer_judge_reasoning_effort"])
        self.assertEqual(
            metadata["server_file_hashes"],
            memos_locomo_server.SERVER_FILE_SHA256,
        )


class DotenvIsolationTests(unittest.TestCase):
    def test_dotenv_cannot_override_launcher_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "project/locomo/test_locomo_gateway_v1.py"
            script.parent.mkdir(parents=True)
            script.write_text(
                "import os\n"
                "import dotenv\n"
                "dotenv.load_dotenv(dotenv_path='server.env', override=True)\n"
                "assert os.environ['RUN_TAG'] == 'launcher-value'\n",
                encoding="utf-8",
            )
            fake_dotenv = types.ModuleType("dotenv")
            fake_dotenv.load_dotenv = lambda *args, **kwargs: False
            previous = os.environ.get("RUN_TAG")
            os.environ["RUN_TAG"] = "launcher-value"
            try:
                with mock.patch.dict(sys.modules, {"dotenv": fake_dotenv}):
                    module = memos_locomo_server.load_server_module(
                        {"LOCOMO_SERVER_SCRIPT": str(script)}
                    )
            finally:
                if previous is None:
                    os.environ.pop("RUN_TAG", None)
                else:
                    os.environ["RUN_TAG"] = previous

        self.assertTrue(module.__name__.startswith("_memos_locomo_gateway_"))


if __name__ == "__main__":
    unittest.main()
