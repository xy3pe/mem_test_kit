"""Unit tests for Phase 64 orthogonal ModelProfile & SystemProfile stores."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "template"))

from evaluation.control import console_profiles as profiles


def _sample_model_payload(**overrides):
    base_llm = {
        "model": "DeepSeek-V4.1-Flash-1017",
        "base_url": "https://113.46.219.251/v1",
        "api_key_env": "CONSOLE_DEFAULT_API_KEY",
        "max_tokens": 65536,
        "temperature": 0.0,
        "thinking_enabled": False,
        "reasoning_effort": "",
        "rpm": 45.0,
        "timeout_seconds": 180.0,
        "ssl_verify": False,
    }
    doc = {
        "name": "测试模型组",
        "description": "5 角色测试",
        "roles": {
            "construction_llm": dict(base_llm),
            "qa_llm": dict(base_llm),
            "judge_llm": dict(base_llm),
            "embedding": {
                "model": "bge-m3:567m",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key_env": "",
                "dimensions": 1024,
                "max_batch": 64,
                "timeout_seconds": 120.0,
                "ssl_verify": False,
            },
            "reranker": {
                "enabled": False,
                "model": "",
                "base_url": "",
                "api_key_env": "",
                "dialect": "cohere",
                "timeout_seconds": 120.0,
                "ssl_verify": False,
            },
        },
    }
    doc.update(overrides)
    return doc


class ConsoleProfilesUnitTests(unittest.TestCase):
    def test_canvas_conflict_cannot_replace_saved_profile_or_launch_with_another_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            method = {"base_preset": "baseline_top50", "access_mode": "mcp"}
            model = profiles.save_model_profile(root, _sample_model_payload(id="canvas-model"), kit=ROOT)
            plan = profiles.save_system_profile(root, {"name": "原方案", "method": method,
                "preferred_model_profile_id": model["id"]}, kit=ROOT)
            for key, value in (("vector_store.default.params.dim", 512),
                               ("retriever.default.params.top_kk", 9),
                               ("globals.schema_temporal_enabled", True),
                               ("engine.default.params.message_type_key", "kind"),
                               ("globals.evaluation_retrieval_pipeline", "missing"),
                               ("engine.default.params.retrieval_pipelines", {"audit": {"retriever": "missing"}}),
                               ("engine.default.params.retrieval_pipelines", {"audit": {"retriever": "default",
                                   "memory_types": ["fact"], "exclude_memory_types": ["fact"]}}),
                               ("engine.default.params.mode_evolvers", {"forget": {"evolver": "missing"}}),
                               ("config_source.default.params.values.llm_active", "no_such_role")):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                    profiles.save_system_profile(root, {**plan, "method": {**method, "overrides": {key: value}}},
                                                 profile_id=plan["id"], kit=ROOT)
                self.assertEqual(profiles.get_system_profile(root, plan["id"])["updated"], plan["updated"])
            aliased = {**method, "overrides": {
                "globals.evaluation_llm_instances": {"alternative": {"source": "default", "new_instance": False}},
                "config_source.default.params.values.llm_active": "alternative",
                "llm.default.new_instance": True,
            }}
            with self.assertRaisesRegex(ValueError, "llm.default.new_instance"):
                profiles.save_system_profile(root, {**plan, "method": aliased}, profile_id=plan["id"], kit=ROOT)
            plan["method"]["overrides"] = {"vector_store.default.params.dim": 1024}
            model["roles"]["embedding"]["dimensions"] = 512
            with self.assertRaisesRegex(ValueError, "vector_store.default.params.dim"):
                profiles.compile_profile_to_console_config(plan, model, sample="fixture")

    def test_portable_canvas_yaml_preserves_method_and_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = profiles.save_system_profile(root, {"name": "接入测试", "preferred_model_profile_id": "default", "cutoff": 8, "cutoffs": [4, 8],
                "method": {"base_preset": "baseline_top50", "engine": "agent", "access_mode": "mcp",
                           "overrides": {"associator.default.params.associator_deep_discovery": False}}}, kit=ROOT)
            text = profiles.system_profile_yaml(plan)
            restored = profiles.parse_system_profile_yaml(text, access_mode="mcp")
            copy = profiles.save_system_profile(root, {**restored, "name": "副本", "preferred_model_profile_id": "default", "cutoff": 8, "cutoffs": [4, 8]}, kit=ROOT)
            self.assertEqual(copy["config_fingerprint"], plan["config_fingerprint"])
            self.assertEqual(profiles.system_profile_yaml(copy), text)
            with self.assertRaisesRegex(ValueError, "重复"):
                profiles.parse_system_profile_yaml(text + "\nglobals: {}\n")
            with self.assertRaisesRegex(ValueError, "cutof"):
                profiles.parse_system_profile_yaml(text + "\ncutof: 32\n")

    def test_canvas_model_reference_and_aligned_yaml_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = profiles.save_system_profile(root, {"name": "基线", "preferred_model_profile_id": "default", "method": {"base_preset": "baseline_top50"}}, kit=ROOT)
            profiles.save_model_profile(root, _sample_model_payload(id="alternate"), kit=ROOT)
            new = profiles.save_system_profile(root, {
                "name": "修改", "preferred_model_profile_id": "alternate",
                "method": {**old["method"], "overrides": {"fuser.default.params.fusion_rrf_k": 12}},
            }, kit=ROOT)
            with self.assertRaisesRegex(ValueError, "正在被"):
                profiles.delete_model_profile(root, "alternate", kit=ROOT)
            with self.assertRaises(FileNotFoundError):
                profiles.save_system_profile(root, {**new, "preferred_model_profile_id": "missing"}, kit=ROOT)
            edit = {**new, "name": "已更新", "expected_updated": new["updated"]}
            profiles.save_system_profile(root, edit, profile_id=new["id"], kit=ROOT)
            with self.assertRaisesRegex(ValueError, "其他页面"):
                profiles.save_system_profile(root, edit, profile_id=new["id"], kit=ROOT)
            rows = profiles.diff_system_profiles(root, old["id"], new["id"], kit=ROOT)["yaml_rows"]
            self.assertTrue(any(row["kind"] != "equal" and "fusion_rrf_k" in str(row) for row in rows))
            for side, plan in (("left", old), ("right", new)):
                lines = [row[side] for row in rows if row[side] is not None]
                self.assertEqual([n for n, _ in lines], list(range(1, len(lines) + 1)))
                doc = yaml.safe_load("\n".join(line for _, line in lines))
                self.assertEqual(doc, plan["native_config"])
                self.assertNotIn("preferred_model_profile_id", doc)

    def test_model_profile_rejects_plaintext_api_key(self):
        bad = _sample_model_payload()
        bad["roles"]["construction_llm"]["api_key_env"] = "sk-secret123456"
        with self.assertRaisesRegex(ValueError, "明文 API Key"):
            profiles.validate_model_profile(bad)

        bad2 = _sample_model_payload()
        bad2["roles"]["judge_llm"]["api_key_env"] = "not a valid env"
        with self.assertRaisesRegex(ValueError, "环境变量名"):
            profiles.validate_model_profile(bad2)

    def test_model_profile_fingerprints_isolate_transport_and_judge(self):
        p1 = profiles.validate_model_profile(_sample_model_payload(), profile_id="m1")

        # Changing transport fields (base_url, rpm, timeout, api_key_env) must NOT alter semantic fingerprints
        p_transport = _sample_model_payload()
        p_transport["roles"]["construction_llm"]["base_url"] = "https://proxy.example.com/v1"
        p_transport["roles"]["construction_llm"]["rpm"] = 120.0
        p_transport["roles"]["construction_llm"]["api_key_env"] = "ALT_API_KEY"
        p2 = profiles.validate_model_profile(p_transport, profile_id="m2")
        self.assertEqual(p1["sut_model_fingerprint"], p2["sut_model_fingerprint"])
        self.assertEqual(p1["judge_model_fingerprint"], p2["judge_model_fingerprint"])
        self.assertNotEqual(p1["deployment_fingerprint"], p2["deployment_fingerprint"])

        # Changing judge_llm model changes ONLY judge_model_fingerprint, not sut_model_fingerprint
        p_judge = _sample_model_payload()
        p_judge["roles"]["judge_llm"]["model"] = "Qwen3-235B-Judge"
        p3 = profiles.validate_model_profile(p_judge, profile_id="m3")
        self.assertEqual(p1["sut_model_fingerprint"], p3["sut_model_fingerprint"])
        self.assertNotEqual(p1["judge_model_fingerprint"], p3["judge_model_fingerprint"])

    def test_system_profile_rejects_deployment_and_runtime_fields_in_method(self):
        for bad_key, bad_val in [
            ("sut_source", {"repo_url": "", "ref": "feat/x"}),
            ("redis_port", 6379),
            ("endpoint", "http://127.0.0.1:8000/v1"),
            ("api_key", "sk-123"),
            ("workers", 8),
            ("sample", "mini"),
        ]:
            with self.subTest(bad_key=bad_key):
                with self.assertRaisesRegex(ValueError, "纯方法配置"):
                    profiles.validate_system_profile({
                        "name": "bad",
                        "subject_id": "agent_memory",
                        "cutoff": 50,
                        "method": {
                            "engine": "in_memory",
                            "access_mode": "sdk",
                            "infer": True,
                            "classifier": "llm",
                            "rewrite": False,
                            "overrides": {},
                            bad_key: bad_val,
                        },
                    })

    def test_system_profile_revision_history_fingerprint_and_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_a = profiles.save_system_profile(
                root,
                {
                    "id": "baseline_a",
                    "name": "Baseline A",
                    "preferred_model_profile_id": "default",
                    "description": "initial",
                    "subject_id": "agent_memory",
                    "cutoff": 50,
                    "daily_routine": True,
                    "method": {
                        "engine": "in_memory",
                        "access_mode": "sdk",
                        "infer": True,
                        "classifier": "llm",
                        "rewrite": False,
                        "overrides": {},
                    },
                },
                kit=ROOT,
            )
            self.assertEqual(p_a["revision"], 1)
            fp1 = p_a["config_fingerprint"]

            # Metadata-only update (name/description/daily_routine) keeps same fingerprint & revision
            p_a2 = profiles.save_system_profile(
                root,
                {**p_a, "name": "Baseline A Renamed", "daily_routine": False},
                profile_id="baseline_a",
                kit=ROOT,
            )
            self.assertEqual(p_a2["config_fingerprint"], fp1)
            self.assertEqual(p_a2["revision"], 1)

            # Method change bumps revision & appends snapshot to history
            p_a3 = profiles.save_system_profile(
                root,
                {
                    **p_a2,
                    "method": {
                        **p_a2["method"],
                        "rewrite": True,
                        "overrides": {"fuser.default.target": "BM25_scored_fuser"},
                    },
                },
                profile_id="baseline_a",
                kit=ROOT,
            )
            self.assertEqual(p_a3["revision"], 2)
            self.assertNotEqual(p_a3["config_fingerprint"], fp1)
            self.assertEqual(len(p_a3["history"]), 1)

            # Create profile B and verify structured diff
            profiles.save_system_profile(
                root,
                {
                    "id": "baseline_b",
                    "name": "Baseline B",
                    "preferred_model_profile_id": "default",
                    "subject_id": "agent_memory",
                    "cutoff": 20,
                    "method": {
                        "engine": "in_memory",
                        "access_mode": "sdk",
                        "infer": False,
                        "classifier": "keyword",
                        "rewrite": False,
                        "overrides": {},
                    },
                },
                kit=ROOT,
            )
            diff_doc = profiles.diff_system_profiles(root, "baseline_a", "baseline_b", kit=ROOT)
            self.assertFalse(diff_doc["same"])
            paths = {c["path"] for c in diff_doc["changes"]}
            self.assertIn("cutoff", paths)
            self.assertIn("native.globals.add_infer", paths)
            self.assertIn("native.classifier.default.target", paths)
            self.assertIn("native.fuser.default.target", paths)

    def test_model_profile_crud_and_server_side_credential_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = profiles.list_model_profiles(root, kit=ROOT)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], "default")

            saved = profiles.save_model_profile(root, _sample_model_payload(id="alt", name="Alt"), kit=ROOT)
            self.assertEqual(saved["id"], "alt")
            keys = profiles.resolve_model_profile_credentials(
                saved,
                {"CONSOLE_DEFAULT_API_KEY": "env-secret-val"},
                ephemeral_keys={"judge_api_key": "override-judge"},
            )
            self.assertEqual(keys["api_key"], "env-secret-val")
            self.assertEqual(keys["judge_api_key"], "override-judge")
            self.assertEqual(keys["embedding_api_key"], "no-auth")

            profiles.delete_model_profile(root, "alt", kit=ROOT)
            self.assertEqual(len(profiles.list_model_profiles(root, kit=ROOT)), 1)
            with self.assertRaisesRegex(ValueError, "至少需要保留一个"):
                profiles.delete_model_profile(root, "default", kit=ROOT)

    def test_default_model_profile_seeds_embedding_from_bench_local_env(self):
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            bench = Path(tmp) / "bench"
            kit = Path(tmp) / "console-kit"
            (bench / "mem_test_kit/local-mini8").mkdir(parents=True)
            (kit / "local-mini8").mkdir(parents=True)
            (kit / "local-mini8/daily_suite.yml").write_text(
                (ROOT / "local-mini8/daily_suite.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            # Stale kit local.env must lose to bench/mem_test_kit/local-mini8/local.env
            (kit / "local-mini8/local.env").write_text(
                'export EMBED_MODEL_NAME="wrong-local"\nexport EMBED_BASE_URL="http://127.0.0.1:11434/v1"\n',
                encoding="utf-8",
            )
            (bench / "mem_test_kit/local-mini8/local.env").write_text(
                'export MODEL_NAME="DeepSeek-V4.1-Flash-1017"\n'
                'export API_BASE="https://113.46.219.251/v1"\n'
                'export EMBED_MODEL_NAME="BAAI/bge-m3"  # inline comment\n'
                'export EMBED_BASE_URL="https://api.siliconflow.cn/v1"\n'
                'export EMBED_API_KEY="sk-embed-from-bench"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CONSOLE_DEFAULT_API_KEY": "sk-llm"}, clear=True):
                items = profiles.list_model_profiles(root, kit=kit, bench=bench)
                self.assertEqual(len(items), 1)
                emb = items[0]["roles"]["embedding"]
                self.assertEqual(emb["model"], "BAAI/bge-m3")
                self.assertEqual(emb["base_url"], "https://api.siliconflow.cn/v1")
                self.assertEqual(emb["api_key_env"], "EMBED_API_KEY")

                eff_env = profiles.effective_credential_env(os.environ, kit=kit, bench=bench)
                resolved = profiles.resolve_model_profile_credentials(items[0], eff_env)
                self.assertEqual(resolved["api_key"], "sk-llm")
                self.assertEqual(resolved["embedding_api_key"], "sk-embed-from-bench")


if __name__ == "__main__":
    unittest.main()
