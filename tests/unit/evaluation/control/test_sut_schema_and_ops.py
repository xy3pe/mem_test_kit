"""Unit tests for Phase 67 static SUT schema loader and console_ops (daily_prune + alert policy)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "template"))

from evaluation.control import canonical_method_profile as cmp_mod
from evaluation.control import console_ops
from evaluation.control import sut_schema


class SutSchemaAndOpsUnitTests(unittest.TestCase):
    def test_load_sut_schema_falls_back_cleanly_when_missing_or_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            sut = Path(tmp)
            missing = sut_schema.load_sut_schema(sut)
            self.assertEqual(missing["source"], "bundled_fallback")
            self.assertGreater(missing["parameter_count"], 10)
            self.assertEqual(missing["extra_parameter_count"], 0)

            (sut / "config_schema.json").write_text("{not valid json", encoding="utf-8")
            corrupt = sut_schema.load_sut_schema(sut)
            self.assertEqual(corrupt["source"], "bundled_fallback")
            self.assertIn("读取失败", corrupt["fallback_reason"])

    def test_load_sut_schema_reads_static_file_and_strips_forbidden_secret_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            sut = Path(tmp)
            (sut / "config_schema.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "revision": "deadbeef1234",
                    "parameters": {
                        "retriever.default.params.custom_decay": {
                            "type": "number",
                            "label": "自定义衰减",
                            "min": 0.0,
                            "max": 1.0,
                            "default": 0.5,
                        },
                        "globals.llm_api_key": {
                            "type": "text",
                            "label": "SHOULD BE STRIPPED",
                        },
                    },
                    "targets": {"fuser": ["custom_fuser_v2"]},
                    "schema_files": ["entity_schema_custom.json"],
                }),
                encoding="utf-8",
            )
            loaded = sut_schema.load_sut_schema(sut)
            self.assertEqual(loaded["source"], "sut_file")
            self.assertEqual(loaded["extra_parameter_count"], 1)
            self.assertIn("retriever.default.params.custom_decay", loaded["parameters"])
            self.assertNotIn("globals.llm_api_key", loaded["parameters"])
            self.assertIn("custom_fuser_v2", loaded["targets"]["fuser"])
            self.assertIn("entity_schema_custom.json", loaded["schema_files"])

            # Dynamic bounds from SUT schema enforce validation in canonical_method_profile
            with self.assertRaisesRegex(ValueError, "超出数值范围"):
                cmp_mod.validate_canonical_method(
                    {
                        "base_preset": "baseline_top50",
                        "overrides": {"retriever.default.params.custom_decay": 2.5},
                    },
                    extra_specs=loaded["parameters"],
                )

    def test_alert_policy_validation_persistence_and_env_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default_pol = console_ops.get_alert_policy(root)
            self.assertFalse(default_pol["enabled"])
            self.assertEqual(console_ops.alert_env_overrides(root), {})

            with self.assertRaisesRegex(ValueError, "webhook_url"):
                console_ops.save_alert_policy(root, {"enabled": True, "webhook_url": ""})
            with self.assertRaisesRegex(ValueError, "无内嵌凭据"):
                console_ops.save_alert_policy(root, {"enabled": True, "webhook_url": "https://user:pass@hooks.example.com/a"})

            saved = console_ops.save_alert_policy(
                root,
                {
                    "enabled": True,
                    "webhook_url": "https://hooks.example.com/mem2",
                    "max_score_drop_pct": 2.5,
                    "max_retrieval_p95_increase_pct": 20.0,
                    "notify_on_judge_change": True,
                },
            )
            self.assertTrue(saved["enabled"])
            env_map = console_ops.alert_env_overrides(root)
            self.assertEqual(env_map["DAILY_NOTIFY_WEBHOOK_URL"], "https://hooks.example.com/mem2")
            self.assertEqual(env_map["DAILY_GATE_MAX_SCORE_DROP_PCT"], "2.5")

    def test_run_maintenance_prune_uses_injected_callback(self):
        captured: dict[str, object] = {}

        def fake_prune(root, *, keep_days, apply, skip_backend):
            captured.update(
                root=root, keep_days=keep_days, apply=apply, skip_backend=skip_backend
            )
            return {"deleted": 0}

        with tempfile.TemporaryDirectory() as tmp:
            res = console_ops.run_maintenance_prune(
                Path(tmp),
                prune_fn=fake_prune,
                keep_days=14,
                apply=True,
                skip_backend=True,
            )
            self.assertEqual(res, {"deleted": 0})
            self.assertEqual(captured["keep_days"], 14)
            self.assertIs(captured["apply"], True)
            self.assertIs(captured["skip_backend"], True)
            with self.assertRaises(ValueError):
                console_ops.run_maintenance_prune(Path(tmp), prune_fn=fake_prune, keep_days=0)


if __name__ == "__main__":
    unittest.main()
