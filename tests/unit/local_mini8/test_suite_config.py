"""Unit tests for local-mini8 declarative suite configuration."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from suite_config import SuiteConfigError, load_suite_config


class SuiteConfigTests(unittest.TestCase):
    def test_default_daily_suite_loads_and_filters_targets(self) -> None:
        suite = load_suite_config(
            MINI8_DIR / "daily_suite.yml",
            env={
                "MODEL_NAME": "Test-Model-V1",
                "API_BASE": "http://127.0.0.1:9999/v1",
                "EMBED_MODEL_NAME": "bge-m3:test",
                "EMBED_BASE_URL": "http://127.0.0.1:11434/v1",
            },
        )
        enabled = suite.select_targets()
        self.assertEqual(
            [t.id for t in enabled],
            [
                "agent_memory__baseline_top50",
                "agent_memory__infer_false_keyword_top50",
                "resurface__default_top50",
                "mnemotree__default_top50",
            ],
        )
        self.assertEqual(enabled[0].llm.model, "Test-Model-V1")
        self.assertEqual(enabled[0].embedding.model, "bge-m3:test")
        self.assertEqual(
            enabled[0].sampling_config.name, "multi_dataset_sampling.daily.yml"
        )
        self.assertTrue(enabled[0].sampling_config.is_file())

        smoke_suite = load_suite_config(
            MINI8_DIR / "daily_suite.yml",
            env={"MINI8_SAMPLING_CONFIG": "sampling.yml", "MINI8_WORKERS": "16"},
        )
        self.assertEqual(
            smoke_suite.select_targets()[0].sampling_config.name, "sampling.yml"
        )
        self.assertEqual(smoke_suite.select_targets()[0].workers, 16)

        explicit_disabled = suite.select_targets(
            target_ids=("agent_memory__baseline_5cutoffs",)
        )
        self.assertEqual(len(explicit_disabled), 1)
        self.assertEqual(explicit_disabled[0].cutoffs, (10, 20, 50, 100, 200))
        self.assertEqual(explicit_disabled[0].primary_cutoff, 50)

        competitors = suite.select_targets(subjects=("resurface", "mnemotree"))
        self.assertEqual(
            {t.subject_id for t in competitors}, {"resurface", "mnemotree"}
        )

        spec = enabled[1].to_run_spec(
            run_date="2026-11-30",
            run_id="daily-test-1",
            kit_commit="abc123",
            subject_commit="def456",
            method_fingerprint="mf-1",
            deployment_id="dep-1",
            selection_digest="sel-1",
            selection_key="local-mini8-v1",
            cache_dir="/tmp/cache",
            embedding_digest="emb-1",
        )
        self.assertEqual(spec["subject"]["subject_type"], "agent_memory")
        self.assertEqual(spec["config_group"]["name"], "infer_false_keyword_top50")
        self.assertFalse(spec["config_group"]["system_params"]["infer"])
        self.assertEqual(spec["config_group"]["system_params"]["classifier"], "keyword")

    def test_invalid_configs_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_cutoff = Path(tmp) / "bad_cutoff.yml"
            bad_cutoff.write_text(
                """
suite_version: 1
defaults:
  llm: {model: m, endpoint: http://x}
  embedding: {model: e, endpoint: http://y}
targets:
  - id: t1
    subject_id: agent_memory
    subject_name: Agent Memory
    subject_type: agent_memory
    config_group: g1
    cutoffs: [10, 20]
    primary_cutoff: 50
""",
                encoding="utf-8",
            )
            with self.assertRaises(SuiteConfigError):
                load_suite_config(bad_cutoff)

            dup_pair = Path(tmp) / "dup_pair.yml"
            dup_pair.write_text(
                """
suite_version: 1
defaults:
  llm: {model: m, endpoint: http://x}
  embedding: {model: e, endpoint: http://y}
targets:
  - id: t1
    subject_id: agent_memory
    subject_name: Agent Memory
    subject_type: agent_memory
    config_group: same_group
  - id: t2
    subject_id: agent_memory
    subject_name: Agent Memory
    subject_type: agent_memory
    config_group: same_group
""",
                encoding="utf-8",
            )
            with self.assertRaises(SuiteConfigError):
                load_suite_config(dup_pair)

            bad_cache = Path(tmp) / "bad_cache.yml"
            bad_cache.write_text(
                """
suite_version: 1
defaults:
  llm: {model: m, endpoint: http://x}
  embedding: {model: e, endpoint: http://y}
  cache: {llm_cache_mode: invalid_mode}
targets:
  - id: t1
    subject_id: agent_memory
    subject_name: Agent Memory
    subject_type: agent_memory
    config_group: g1
""",
                encoding="utf-8",
            )
            with self.assertRaises(SuiteConfigError):
                load_suite_config(bad_cache)

    def test_unknown_target_id_raises(self) -> None:
        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        with self.assertRaises(SuiteConfigError):
            suite.select_targets(target_ids=("does_not_exist",))

    def test_workers_auto_resolves_by_cpu_count(self) -> None:
        from unittest import mock

        with mock.patch("os.cpu_count", return_value=8):
            suite8 = load_suite_config(MINI8_DIR / "daily_suite.yml", env={"MINI8_WORKERS": "auto"})
            self.assertEqual(suite8.targets[0].workers, 16)
        with mock.patch("os.cpu_count", return_value=32):
            suite32 = load_suite_config(MINI8_DIR / "daily_suite.yml", env={"MINI8_WORKERS": "auto"})
            self.assertEqual(suite32.targets[0].workers, 32)


if __name__ == "__main__":
    unittest.main()
