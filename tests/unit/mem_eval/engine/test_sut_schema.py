"""Unit tests for ``mem_eval.engine.sut_schema`` static declarative SUT schema loader."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mem_eval.engine import method_profile as cmp_mod
from mem_eval.engine import sut_schema


class SutSchemaUnitTests(unittest.TestCase):
    def test_load_sut_schema_falls_back_cleanly_when_missing_or_corrupt(self) -> None:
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

    def test_load_sut_schema_reads_static_file_and_strips_forbidden_secret_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sut = Path(tmp)
            (sut / "config_schema.json").write_text(
                json.dumps(
                    {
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
                    }
                ),
                encoding="utf-8",
            )
            loaded = sut_schema.load_sut_schema(sut)
            self.assertEqual(loaded["source"], "sut_file")
            self.assertEqual(loaded["extra_parameter_count"], 1)
            self.assertIn("retriever.default.params.custom_decay", loaded["parameters"])
            self.assertNotIn("globals.llm_api_key", loaded["parameters"])
            self.assertIn("custom_fuser_v2", loaded["targets"]["fuser"])
            self.assertIn("entity_schema_custom.json", loaded["schema_files"])

            with self.assertRaisesRegex(ValueError, "超出数值范围"):
                cmp_mod.validate_canonical_method(
                    {
                        "base_preset": "baseline_top50",
                        "overrides": {"retriever.default.params.custom_decay": 2.5},
                    },
                    extra_specs=loaded["parameters"],
                )


if __name__ == "__main__":
    unittest.main()
