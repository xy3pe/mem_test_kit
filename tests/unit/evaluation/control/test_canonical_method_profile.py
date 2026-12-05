"""Unit tests for Phase 65 Canonical Agent Memory Method Profile."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "template"))

from evaluation.control import canonical_method_profile as cmp_mod
from evaluation.control import console_profiles as profiles


class CanonicalMethodProfileTests(unittest.TestCase):
    def test_feature_pack_dependencies_and_conflicts(self):
        # schema_temporal automatically pulls in write_infer prerequisite
        validated = cmp_mod.validate_canonical_method({
            "base_preset": "baseline_top50",
            "feature_packs": ["hybrid_recall", "schema_temporal"],
            "overrides": {},
        })
        self.assertIn("write_infer", validated["feature_packs"])
        self.assertIn("schema_temporal", validated["feature_packs"])

        # api_rerank and overlap_rerank are mutually exclusive
        with self.assertRaisesRegex(ValueError, "冲突"):
            cmp_mod.validate_canonical_method({
                "base_preset": "baseline_top50",
                "feature_packs": ["hybrid_recall", "api_rerank", "overlap_rerank"],
            })

    def test_open_schema_allows_future_mem2_params_but_rejects_deployment_and_secrets(self):
        # Future unknown mem2.0 method param passes cleanly (no closed-key breakage!)
        res = cmp_mod.resolve_canonical_method({
            "base_preset": "baseline_top50",
            "feature_packs": ["write_infer", "hybrid_recall"],
            "overrides": {"retriever.default.params.future_decay_alpha": 0.42},
        })
        self.assertEqual(res["resolved"]["retriever"]["default"]["params"]["future_decay_alpha"], 0.42)
        self.assertEqual(res["diff_vs_base"]["retriever.default.params.future_decay_alpha"], 0.42)

        # Deployment/secret/port fields are strictly forbidden
        for bad_key in (
            "globals.llm_base_url",
            "globals.llm_api_key",
            "kv_store.default.params.url",
            "fulltext_store.default.params.hosts",
            "vector_store.default.params.uri",
            "globals.log_level",
        ):
            with self.subTest(bad_key=bad_key):
                with self.assertRaisesRegex(ValueError, "禁止写入纯方法覆写"):
                    cmp_mod.validate_canonical_method({
                        "base_preset": "baseline_top50",
                        "overrides": {bad_key: "http://example.com"},
                    })

    def test_equivalent_pack_and_override_configs_produce_identical_fingerprint(self):
        # Expressing query_rewrite via Feature Pack vs manual override must yield the exact same fingerprint
        via_pack = cmp_mod.resolve_canonical_method({
            "base_preset": "baseline_top50",
            "feature_packs": ["write_infer", "hybrid_recall", "query_rewrite"],
            "overrides": {},
        })
        via_override = cmp_mod.resolve_canonical_method({
            "base_preset": "baseline_top50",
            "feature_packs": ["write_infer", "hybrid_recall"],
            "overrides": {"query_parser.default.params.rewrite_enabled": True},
        })
        self.assertEqual(via_pack["config_fingerprint"], via_override["config_fingerprint"])

    def test_full_yaml_bidirectional_roundtrip_and_diff_vs_base(self):
        orig = cmp_mod.resolve_canonical_method({
            "base_preset": "baseline_top50",
            "feature_packs": ["write_infer", "hybrid_recall", "layered_index", "query_rewrite"],
            "overrides": {"fuser.default.params.fusion_rrf_k": 42},
        })
        self.assertIn("globals.layers_index_enabled", orig["diff_vs_base"])
        self.assertIn("fuser.default.params.fusion_rrf_k", orig["diff_vs_base"])

        roundtrip = cmp_mod.canonical_from_full_yaml(orig["full_yaml"], base_preset="baseline_top50")
        self.assertEqual(roundtrip["config_fingerprint"], orig["config_fingerprint"])
        self.assertIn("layered_index", roundtrip["canonical"]["feature_packs"])
        self.assertIn("query_rewrite", roundtrip["canonical"]["feature_packs"])
        self.assertEqual(roundtrip["canonical"]["overrides"].get("fuser.default.params.fusion_rrf_k"), 42)

    def test_compile_canonical_to_memory_api_preserves_base_transport_and_applies_method(self):
        base_doc = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text(encoding="utf-8"))
        compiled = cmp_mod.compile_canonical_to_memory_api(
            base_doc["memory_api"],
            {
                "engine": "cloud",
                "base_preset": "l0_l1_layered",
                "feature_packs": ["write_infer", "hybrid_recall", "layered_index"],
                "overrides": {"fuser.default.target": "BM25_scored_fuser"},
            },
        )
        mem = compiled["memory_api"]
        self.assertTrue(mem["globals"]["layers_index_enabled"])
        self.assertEqual(mem["fuser"]["default"]["target"], "BM25_scored_fuser")
        self.assertEqual(mem["engine"]["default"]["target"], "cloud")
        # Transport/evaluation bindings from base_doc remain untouched
        self.assertEqual(mem["llm"]["default"]["target"], "evaluation_llm")
        self.assertEqual(mem["kv_store"]["default"]["params"]["url"], "${REDIS_URL:-redis://127.0.0.1:6379/0}")

    def test_system_profile_accepts_canonical_method_and_migrates_legacy(self):
        sp = profiles.validate_system_profile({
            "id": "canon_layered",
            "name": "Layered Canonical",
            "subject_id": "agent_memory",
            "cutoff": 50,
            "method": {
                "base_preset": "l0_l1_layered",
                "feature_packs": ["write_infer", "hybrid_recall", "layered_index"],
                "overrides": {},
            },
        })
        self.assertEqual(sp["method"]["schema_version"], 2)
        migrated = cmp_mod.migrate_legacy_method_to_canonical({
            "engine": "in_memory",
            "access_mode": "sdk",
            "infer": False,
            "classifier": "keyword",
            "rewrite": True,
            "overrides": {"fuser.default.params.fusion_rrf_k": 35},
        })
        self.assertIn("query_rewrite", migrated["feature_packs"])
        self.assertNotIn("write_infer", migrated["feature_packs"])
        self.assertEqual(migrated["overrides"]["fuser.default.params.fusion_rrf_k"], 35)


if __name__ == "__main__":
    unittest.main()
