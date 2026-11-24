from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from template.locomo.gateway_simulation import (
    build_simulation_environment,
    preflight_simulation,
    run_simulation,
    verify_simulation_artifacts,
)


class SimulationEnvironmentTests(unittest.TestCase):
    def test_forces_isolated_slice_and_unique_simulation_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            values = build_simulation_environment(
                {
                    "RUN_TAG": "gateway-sim-test",
                    "SCOPE_TAG": "gateway-sim-test",
                    "SIMULATION_RUNS_ROOT": temporary,
                }
            )

        self.assertEqual(values["CONV_IDS"], "0")
        self.assertEqual(values["MAX_SESSIONS"], "1")
        self.assertEqual(values["MAX_TURNS"], "5")
        self.assertEqual(values["MAX_QA"], "1")
        self.assertEqual(values["CUTOFFS"], "10")
        self.assertEqual(values["CONCURRENCY"], "1")
        self.assertEqual(values["SKIP_WRITE"], "0")
        self.assertEqual(values["RESUME"], "0")
        self.assertEqual(values["LOCOMO_WARM_PROBE_ENABLED"], "true")
        self.assertEqual(values["MODEL_IO_CAPTURE_STAGES"], "extract")
        output_dir = Path(values["OUTPUT_DIR"])
        cache_path = Path(values["LOCOMO_CACHE_PATH"])
        self.assertTrue(cache_path.is_relative_to(output_dir))
        self.assertTrue(Path(values["OUTPUT_DIR"]).name.endswith("gateway-sim-test"))

    def test_rejects_formal_scope_or_cache_bypass(self) -> None:
        with self.assertRaisesRegex(ValueError, "RUN_TAG"):
            build_simulation_environment({"RUN_TAG": "formal-run"})
        with self.assertRaisesRegex(ValueError, "SCOPE_TAG"):
            build_simulation_environment(
                {
                    "RUN_TAG": "gateway-sim-a",
                    "SCOPE_TAG": "gateway-sim-b",
                }
            )
        with self.assertRaisesRegex(ValueError, "LOCOMO_CACHE_MODE"):
            build_simulation_environment(
                {
                    "RUN_TAG": "gateway-sim-a",
                    "LOCOMO_CACHE_MODE": "bypass",
                }
            )

    def test_rejects_launcher_owned_output_directory(self) -> None:
        with self.assertRaisesRegex(ValueError, "OUTPUT_DIR"):
            build_simulation_environment(
                {
                    "RUN_TAG": "gateway-sim-a",
                    "OUTPUT_DIR": "/tmp/not-owned-by-launcher",
                }
            )

    def test_preflight_composes_private_keys_config_and_retention(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            llm_key = root / "llm.keys"
            embedding_key = root / "embedding.keys"
            llm_key.write_text(
                "llm-key-1\nllm-key-2\nllm-key-3\nllm-key-4\n",
                encoding="utf-8",
            )
            embedding_key.write_text("embedding-key\n", encoding="utf-8")
            llm_key.chmod(0o600)
            embedding_key.chmod(0o600)
            result = preflight_simulation(
                {
                    "RUN_TAG": "gateway-sim-preflight",
                    "SCOPE_TAG": "gateway-sim-preflight",
                    "SIMULATION_RUNS_ROOT": str(root / "runs"),
                    "LOCOMO_LLM_MODEL": "glm-5.3",
                    "LOCOMO_EMBED_MODEL": "bge-m3",
                    "LOCOMO_LLM_UPSTREAM_URL": "http://provider.example",
                    "LOCOMO_EMBED_UPSTREAM_URL": "http://provider.example",
                    "LOCOMO_LLM_KEY_FILE": str(llm_key),
                    "LOCOMO_EMBED_KEY_FILE": str(embedding_key),
                    "LOCOMO_CACHE_PATH": str(root / "locomo.sqlite3"),
                }
            )

        self.assertEqual(result["state_retention"], "retain")
        self.assertEqual(result["llm_model"], "glm-5.3")
        self.assertEqual(result["embedding_model"], "bge-m3")
        self.assertEqual(
            result["stage_contract"]["llm_stages"]["dedup_batch"],
            "dedup.batch",
        )


class SimulationArtifactTests(unittest.TestCase):
    def test_requires_all_stages_cache_hit_and_embedding_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "run_meta.json").write_text(
                json.dumps(
                    {
                        "run_tag": "gateway-sim-test",
                        "effective": {
                            "SCOPE_TAG": "gateway-sim-test",
                            "RESUME": False,
                        },
                        "gateway": {
                            "failure": None,
                            "cleanup_errors": [],
                            "business_audit": {
                                "stage_cache_status": {
                                    "extract": {"miss": 1}
                                },
                                "stages": {
                                    "extract": 1,
                                    "answer": 1,
                                    "judge": 1,
                                }
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            (root / "gateway_run_summary.json").write_text(
                json.dumps(
                    {
                        "warm_probe": {
                            "cache_status": "hit",
                            "upstream_requests_delta": 0,
                        },
                        "llm": {
                            "metrics": {
                                "cache": {"hits": 1},
                                "upstream_requests": 3,
                            }
                        },
                        "embedding": {
                            "metrics": {"upstream_requests": 1}
                        },
                    }
                ),
                encoding="utf-8",
            )
            (root / "test_mem_extract_v50.jsonl").write_text(
                '{"derived_count":1}\n',
                encoding="utf-8",
            )
            (root / "test_recall_v50.jsonl").write_text(
                '{"recall_count":1}\n',
                encoding="utf-8",
            )

            evidence = verify_simulation_artifacts(root)

        self.assertEqual(evidence["status"], "passed")
        self.assertEqual(evidence["embedding_upstream_requests"], 1)
        self.assertEqual(evidence["derived_memories"], 1)
        self.assertEqual(evidence["recalled_memories"], 1)
        self.assertEqual(
            evidence["stage_cache_status"]["extract"],
            {"miss": 1},
        )
        self.assertEqual(evidence["state_retention"], "retain")

    def test_rejects_extraction_without_derived_memories(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "run_meta.json").write_text(
                json.dumps(
                    {
                        "effective": {"RESUME": False},
                        "gateway": {
                            "failure": None,
                            "cleanup_errors": [],
                            "business_audit": {
                                "stage_cache_status": {
                                    "extract": {"miss": 1}
                                },
                                "stages": {
                                    "extract": 1,
                                    "answer": 1,
                                    "judge": 1,
                                },
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            (root / "gateway_run_summary.json").write_text(
                "{}",
                encoding="utf-8",
            )
            (root / "test_mem_extract_v50.jsonl").write_text(
                '{"derived_count":0}\n',
                encoding="utf-8",
            )
            (root / "test_recall_v50.jsonl").write_text(
                '{"recall_count":0}\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "derived memories"):
                verify_simulation_artifacts(root)

    def test_rejects_resume_enabled_by_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "run_meta.json").write_text(
                json.dumps(
                    {
                        "run_tag": "gateway-sim-test",
                        "effective": {
                            "SCOPE_TAG": "gateway-sim-test",
                            "RESUME": True,
                        },
                        "gateway": {"failure": None, "cleanup_errors": []},
                    }
                ),
                encoding="utf-8",
            )
            (root / "gateway_run_summary.json").write_text(
                "{}",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "RESUME=0"):
                verify_simulation_artifacts(root)




class SimulationRunPreflightTests(unittest.TestCase):
    def test_accepts_launcher_composed_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            llm_key = root / "llm.keys"
            embedding_key = root / "embedding.keys"
            llm_key.write_text(
                "llm-key-1\nllm-key-2\nllm-key-3\nllm-key-4\n",
                encoding="utf-8",
            )
            embedding_key.write_text("embedding-key\n", encoding="utf-8")
            llm_key.chmod(0o600)
            embedding_key.chmod(0o600)
            result = run_simulation(
                {
                    "RUN_TAG": "gateway-sim-run-preflight",
                    "SCOPE_TAG": "gateway-sim-run-preflight",
                    "SIMULATION_RUNS_ROOT": str(root / "runs"),
                    "LOCOMO_LLM_MODEL": "glm-5.3",
                    "LOCOMO_EMBED_MODEL": "bge-m3",
                    "LOCOMO_LLM_UPSTREAM_URL": "http://provider.example",
                    "LOCOMO_EMBED_UPSTREAM_URL": "http://provider.example",
                    "LOCOMO_LLM_KEY_FILE": str(llm_key),
                    "LOCOMO_EMBED_KEY_FILE": str(embedding_key),
                    "LOCOMO_CACHE_PATH": str(root / "locomo.sqlite3"),
                },
                preflight_only=True,
            )

        self.assertEqual(result["status"], "preflight_passed")
        self.assertTrue(
            Path(result["cache_path"]).is_relative_to(
                Path(result["output_dir"])
            )
        )
        self.assertEqual(result["run_tag"], "gateway-sim-run-preflight")


if __name__ == "__main__":
    unittest.main()
