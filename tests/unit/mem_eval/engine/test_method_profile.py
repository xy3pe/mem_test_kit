"""Unit tests for ``mem_eval.engine.method_profile`` canonical pure-method profile."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from mem_eval.engine import method_profile as cmp_mod

ROOT = Path(__file__).resolve().parents[4]
BASE_SUITE_CONFIG = ROOT / "configs/suites/longmemeval_0804.yml"


def _offline_jiuwen_modules() -> dict[str, types.ModuleType]:
    class _ValidationError(ValueError):
        pass

    class _RelationCatalog:
        def __init__(self, relations: Mapping[str, Any] | None = None) -> None:
            self.types: dict[str, Any] = dict(relations or {})

    def _default_config_dict() -> dict[str, Any]:
        return {
            "tokenizer": {"default": {"target": "jieba", "params": {}}},
            "store_manager": {
                "default": {
                    "target": "composite",
                    "params": {"domain_stores": {"default": {"kv_store": "default"}}},
                }
            },
            "globals": {},
        }

    def _parse_route_table(params: Mapping[str, Any]) -> Mapping[str, Any]:
        return params

    modules: dict[str, types.ModuleType] = {}
    for name in (
        "jiuwen_memory",
        "jiuwen_memory.common",
        "jiuwen_memory.common.errors",
        "jiuwen_memory.common.relations",
        "jiuwen_memory.common.relations.catalog",
        "jiuwen_memory.config",
        "jiuwen_memory.config.defaults",
        "jiuwen_memory.construction",
        "jiuwen_memory.construction.router",
        "jiuwen_memory.control",
        "jiuwen_memory.control.policy_impl",
        "jiuwen_memory.control.policy_impl.dict_policy_manager",
    ):
        modules[name] = types.ModuleType(name)
    modules["jiuwen_memory.common.errors"].ValidationError = _ValidationError  # type: ignore[attr-defined]
    modules["jiuwen_memory.common.relations.catalog"].RelationCatalog = _RelationCatalog  # type: ignore[attr-defined]
    modules["jiuwen_memory.config.defaults"].default_config_dict = _default_config_dict  # type: ignore[attr-defined]
    modules["jiuwen_memory.construction.router"].parse_route_table = _parse_route_table  # type: ignore[attr-defined]
    modules["jiuwen_memory.control.policy_impl.dict_policy_manager"]._DEFAULT_POLICIES = {  # type: ignore[attr-defined]  # pylint: disable=protected-access
        "scope.require_space": "false",
    }
    return modules


@contextmanager
def _with_jiuwen_memory_runtime() -> Iterator[None]:
    if importlib.util.find_spec("jiuwen_memory") is not None:
        yield
        return
    with patch.dict(sys.modules, _offline_jiuwen_modules()):
        yield


class CanonicalMethodProfileTests(unittest.TestCase):
    def test_named_llm_and_document_source_are_bound_at_startup(self) -> None:
        base = yaml.safe_load(BASE_SUITE_CONFIG.read_text(encoding="utf-8"))["memory_api"]
        aliases = {"brief": {"source": "rewrite", "llm_max_tokens": 128}}
        opts = {
            "globals.evaluation_llm_instances": aliases,
            "config_source.default.params.values.llm_active": "brief",
            "globals.evaluation_llm_role_settings": {
                "brief": {"llm_temperature": 0.3, "llm_max_tokens": 128}
            },
            "globals.write_document": True,
        }
        with _with_jiuwen_memory_runtime():
            memory = cmp_mod.compile_canonical_to_memory_api(base, {"overrides": opts})[
                "memory_api"
            ]
        self.assertEqual(memory["llm"]["default"], memory["llm"]["brief"])
        self.assertEqual(memory["llm"]["default"]["params"]["llm_max_tokens"], 128)
        self.assertEqual(memory["llm"]["default"]["params"]["llm_temperature"], 0.3)
        self.assertIs(memory["llm"]["default"]["params"]["llm_token_limit_enabled"], True)
        self.assertEqual(
            memory["llm"]["default"]["params"]["stage"],
            base["llm"]["rewrite"]["params"]["stage"],
        )
        self.assertEqual(
            memory["config_source"]["default"]["params"]["values"]["llm.active"], "brief"
        )
        self.assertEqual(memory["constructor"]["default"]["target"], "document")
        self.assertIn("db_path", memory["shadow_index"]["default"]["params"])
        with _with_jiuwen_memory_runtime(), self.assertRaisesRegex(ValueError, "未装配"):
            cmp_mod.compile_canonical_to_memory_api(
                base,
                {
                    "overrides": {
                        **opts,
                        "config_source.default.params.values.llm_active": "unknown",
                    }
                },
            )

    def test_deployment_settings_are_separate_in_both_launch_projections(self) -> None:
        features = cmp_mod.sdk.canvas_features
        fragments = []
        for transport, verify in (("stdio", True), ("streamable-http", False)):
            overrides = {
                "globals.evaluation_mcp_transport": transport,
                "globals.evaluation_vector_verify_tls": verify,
            }
            params = {
                "canonical_profile": {"overrides": overrides},
                "memory_overrides": dict(overrides),
            }
            memory = {
                "memory_api": {
                    "globals": {
                        "evaluation_mcp_transport": transport,
                        "evaluation_vector_verify_tls": verify,
                    },
                    "vector_store": {
                        "default": {
                            "target": "pgvector",
                            "params": {"ssl_verify": verify, "dim": 128},
                        }
                    },
                }
            }
            method, tree, deployment = features.split_launch_identity(params, memory)
            self.assertEqual(deployment["evaluation_mcp_transport"], transport)
            self.assertEqual(deployment["evaluation_vector_verify_tls"], verify)
            self.assertEqual(params["memory_overrides"], overrides)
            fragments.append((method, tree))
        self.assertEqual(*fragments)

    def test_configured_components_belong_to_canvas_and_preserve_structured_overrides(self) -> None:
        features = cmp_mod.sdk.canvas_features
        owners = {node["id"] for node in cmp_mod.sdk.catalog(method=True)["nodes"]}
        self.assertEqual({p["owner"] for p in features.PARAMETERS.values()} - owners, set())
        base = yaml.safe_load(BASE_SUITE_CONFIG.read_text(encoding="utf-8"))["memory_api"]
        route = [
            {
                "name": "personal",
                "owner": "user",
                "space_template": "user-{user}",
                "fallback": True,
            }
        ]
        document = {
            "overrides": {
                "router.default.params.memory_classes": route,
                "privacy.default.params.rules": [{"level": "S2", "keywords": ["private"]}],
                "continuity.default.params.relation_types": {
                    "sample_relation": {"direction": "both", "symmetric": True}
                },
            }
        }
        with _with_jiuwen_memory_runtime():
            memory = cmp_mod.compile_canonical_to_memory_api(base, document)["memory_api"]
        self.assertIs(memory["globals"]["privacy_enabled"], False)
        self.assertEqual(memory["router"]["default"]["params"]["memory_classes"], route)
        self.assertEqual(memory["continuity"]["default"]["params"]["graph_store"], "evidence")
        self.assertEqual(
            memory["continuity"]["default"]["params"]["relation_types"]["sample_relation"][
                "display_name"
            ],
            "sample_relation",
        )
        self.assertEqual(memory["graph_store"]["evidence"]["params"]["kv_store"], "default")

    def test_structured_component_values_survive_yaml_and_snapshot(self) -> None:
        rules = {"sample_relation": {"direction": "both", "symmetric": True, "transitive": False}}
        method = {
            "access_mode": "mcp",
            "overrides": {
                "continuity.default.params.relation_types": rules,
                "globals.importance_category_map": {"default": "0.58"},
                "globals.policies.hierarchy_enabled": True,
                "tokenizer.default.params.tokenizer_jieba_hmm": False,
            },
        }
        result = cmp_mod.resolve_canonical_method(method)
        imported = cmp_mod.canonical_from_full_yaml(result["full_yaml"], access_mode="mcp")
        self.assertEqual(imported["canonical"]["overrides"], result["canonical"]["overrides"])
        flat = dict(cmp_mod.sdk.flatten(cmp_mod.sdk.validate(result["sdk_profile"])))
        for key, value in method["overrides"].items():
            self.assertEqual(flat[key], value)
        with self.assertRaises(ValueError):
            cmp_mod.validate_canonical_method(
                {
                    "overrides": {
                        "continuity.default.params.relation_types": {
                            "test": {"symmetric": "false"}
                        },
                    }
                }
            )

    def test_partial_instance_settings_preserve_native_dependencies(self) -> None:
        base = yaml.safe_load(BASE_SUITE_CONFIG.read_text(encoding="utf-8"))["memory_api"]
        opts = {
            "globals.policies.superseded_target": "archived",
            "tokenizer.default.params.tokenizer_jieba_hmm": False,
            "store_manager.default.params.domain_stores.default.experience_partition": "experience",
        }
        with _with_jiuwen_memory_runtime():
            doc = cmp_mod.compile_canonical_to_memory_api(base, {"overrides": opts})["memory_api"]
        self.assertEqual(doc["globals"]["policies"]["lifecycle.superseded.target"], "archived")
        self.assertEqual(doc["globals"]["policies"]["scope.require_space"], "false")
        self.assertEqual(doc["tokenizer"]["default"]["target"], "jieba")
        store = doc["store_manager"]["default"]
        self.assertEqual(store["target"], "composite")
        self.assertEqual(store["params"]["domain_stores"]["default"]["kv_store"], "default")

    def test_four_switches_survive_validation_of_frozen_mcp_snapshot(self) -> None:
        switch_keys = (
            "retriever.default.params.secondary_rank_enabled",
            "query_parser.default.params.sanitize_strip_code",
            "globals.importance_category_prompt_enabled",
            "globals.dedup_tier_filter",
        )
        for value in (True, False):
            overrides = {key: value for key in switch_keys}
            snapshot = cmp_mod.to_console_fields({"access_mode": "mcp", "overrides": overrides})[
                "sdk_profile"
            ]
            flat = dict(cmp_mod.sdk.flatten(cmp_mod.sdk.validate(snapshot)))
            for key in overrides:
                self.assertIs(flat[key], value)

    def test_component_switch_uses_same_sdk_assembly_as_pack(self) -> None:
        for pack in ("api_rerank", "entity_recall", "schema_temporal"):
            with self.subTest(pack=pack):
                packed = {"feature_packs": ["write_infer", pack]}
                direct = {
                    "feature_packs": ["write_infer"],
                    "overrides": cmp_mod.FEATURE_PACKS[pack]["patch"],
                }
                expected = cmp_mod.to_console_fields(packed)["sdk_profile"]
                self.assertEqual(cmp_mod.to_console_fields(direct)["sdk_profile"], expected)

    def test_feature_pack_dependencies_and_conflicts(self) -> None:
        validated = cmp_mod.validate_canonical_method(
            {
                "base_preset": "baseline_top50",
                "feature_packs": ["hybrid_recall", "schema_temporal"],
                "overrides": {},
            }
        )
        self.assertIn("write_infer", validated["feature_packs"])
        self.assertIn("schema_temporal", validated["feature_packs"])

        with self.assertRaisesRegex(ValueError, "冲突"):
            cmp_mod.validate_canonical_method(
                {
                    "base_preset": "baseline_top50",
                    "feature_packs": ["hybrid_recall", "api_rerank", "overlap_rerank"],
                }
            )

    def test_open_schema_allows_future_sut_params_but_rejects_deployment_and_secrets(self) -> None:
        res = cmp_mod.resolve_canonical_method(
            {
                "base_preset": "baseline_top50",
                "feature_packs": ["write_infer", "hybrid_recall"],
                "overrides": {"retriever.default.params.future_decay_alpha": 0.42},
            }
        )
        self.assertEqual(
            res["resolved"]["retriever"]["default"]["params"]["future_decay_alpha"], 0.42
        )
        self.assertEqual(res["diff_vs_base"]["retriever.default.params.future_decay_alpha"], 0.42)

        for bad_key in (
            "globals.llm_base_url",
            "globals.llm_api_key",
            "kv_store.default.params.url",
            "fulltext_store.default.params.hosts",
            "vector_store.default.params.uri",
            "globals.log_level",
        ):
            with (
                self.subTest(bad_key=bad_key),
                self.assertRaisesRegex(ValueError, "禁止写入纯方法覆写"),
            ):
                cmp_mod.validate_canonical_method(
                    {
                        "base_preset": "baseline_top50",
                        "overrides": {bad_key: "http://example.com"},
                    }
                )

    def test_equivalent_pack_and_override_configs_produce_identical_fingerprint(self) -> None:
        via_pack = cmp_mod.resolve_canonical_method(
            {
                "base_preset": "baseline_top50",
                "feature_packs": ["write_infer", "hybrid_recall", "query_rewrite"],
                "overrides": {},
            }
        )
        via_override = cmp_mod.resolve_canonical_method(
            {
                "base_preset": "baseline_top50",
                "feature_packs": ["write_infer", "hybrid_recall"],
                "overrides": {"query_parser.default.params.rewrite_enabled": True},
            }
        )
        self.assertEqual(via_pack["config_fingerprint"], via_override["config_fingerprint"])

    def test_full_yaml_bidirectional_roundtrip_and_diff_vs_base(self) -> None:
        orig = cmp_mod.resolve_canonical_method(
            {
                "base_preset": "baseline_top50",
                "feature_packs": ["write_infer", "hybrid_recall", "layered_index", "query_rewrite"],
                "overrides": {"fuser.default.params.fusion_rrf_k": 42},
            }
        )
        self.assertIn("globals.layers_index_enabled", orig["diff_vs_base"])
        self.assertIn("fuser.default.params.fusion_rrf_k", orig["diff_vs_base"])

        roundtrip = cmp_mod.canonical_from_full_yaml(
            orig["full_yaml"], base_preset="baseline_top50"
        )
        self.assertEqual(roundtrip["config_fingerprint"], orig["config_fingerprint"])
        self.assertIn("layered_index", roundtrip["canonical"]["feature_packs"])
        self.assertIn("query_rewrite", roundtrip["canonical"]["feature_packs"])
        self.assertEqual(
            roundtrip["canonical"]["overrides"].get("fuser.default.params.fusion_rrf_k"), 42
        )

    def test_compile_canonical_to_memory_api_preserves_base_transport_and_applies_method(
        self,
    ) -> None:
        base_doc = yaml.safe_load(BASE_SUITE_CONFIG.read_text(encoding="utf-8"))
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
        self.assertEqual(mem["llm"]["default"]["target"], "evaluation_llm")
        self.assertEqual(
            mem["kv_store"]["default"]["params"]["url"],
            "${REDIS_URL:-redis://127.0.0.1:6379/0}",
        )
        for dep in ("embedder", "chunker"):
            self.assertEqual(
                mem["constructor"]["default"]["params"][dep],
                cmp_mod.sdk.EXAMPLE["constructor"]["default"]["params"][dep],
            )

    def test_sdk_profile_compiles_a_named_secondary_scorer_for_the_retriever(self) -> None:
        base = yaml.safe_load(BASE_SUITE_CONFIG.read_text(encoding="utf-8"))["memory_api"]
        method = {"base_preset": "baseline_top50", "feature_packs": ["hybrid_recall"]}
        compiled = cmp_mod.compile_canonical_to_memory_api(base, method)["memory_api"]
        ref = compiled["retriever"]["default"]["params"]["secondary_scorer"]
        self.assertEqual(compiled["secondary_scorer"][ref]["target"], "default")
        self.assertFalse(compiled["retriever"]["default"]["params"]["secondary_rank_enabled"])

        base["secondary_scorer"] = {"default": "custom_impl", "other": "other_impl"}
        base["retriever"]["default"]["params"]["secondary_scorer"] = "other"
        compiled = cmp_mod.compile_canonical_to_memory_api(base, method)["memory_api"]
        self.assertEqual(compiled["secondary_scorer"]["default"]["target"], "custom_impl")
        self.assertEqual(compiled["retriever"]["default"]["params"]["secondary_scorer"], "other")

    def test_canonical_method_validation_and_legacy_migration(self) -> None:
        canonical = cmp_mod.validate_canonical_method(
            {
                "base_preset": "l0_l1_layered",
                "feature_packs": ["write_infer", "hybrid_recall", "layered_index"],
                "overrides": {},
            }
        )
        self.assertEqual(canonical["schema_version"], 2)
        migrated = cmp_mod.migrate_legacy_method_to_canonical(
            {
                "engine": "in_memory",
                "access_mode": "sdk",
                "infer": False,
                "classifier": "keyword",
                "rewrite": True,
                "overrides": {"fuser.default.params.fusion_rrf_k": 35},
            }
        )
        self.assertEqual(migrated["schema_version"], 2)
        self.assertIn("query_rewrite", migrated["feature_packs"])
        self.assertNotIn("write_infer", migrated["feature_packs"])
        self.assertEqual(migrated["overrides"]["fuser.default.params.fusion_rrf_k"], 35)

    def test_compile_backfills_store_bindings_for_hydrated_schema_entity_targets(self) -> None:
        base = yaml.safe_load(BASE_SUITE_CONFIG.read_text(encoding="utf-8"))["memory_api"]
        method = {
            "schema_version": 2,
            "engine": "in_memory",
            "access_mode": "sdk",
            "base_preset": "baseline_top50",
            "feature_packs": ["write_infer", "hybrid_recall"],
            "overrides": {
                "entity_store.default.target": "elasticsearch",
                "fulltext_store.schema_entities.target": "elasticsearch",
                "vector_store.schema_entities.target": "milvus",
            },
        }
        compiled = cmp_mod.compile_canonical_to_memory_api(
            base,
            method,
            embedding_dimensions=1024,
        )["memory_api"]
        vec_se = compiled["vector_store"]["schema_entities"]["params"]
        self.assertEqual(vec_se["uri"], "${MEM_EVAL_MILVUS_URI}")
        self.assertEqual(vec_se["collection"], "${MEM_EVAL_MILVUS_COLLECTION_L0}")
        self.assertEqual(vec_se["dim"], 1024)
        self.assertEqual(vec_se["metric_type"], "IP")
        self.assertEqual(vec_se["consistency_level"], "Session")

        ft_se = compiled["fulltext_store"]["schema_entities"]["params"]
        self.assertEqual(ft_se["hosts"], "${ES_HOSTS}")
        self.assertEqual(ft_se["index"], "${ES_FULLTEXT_INDEX_L0}")

        es_def = compiled["entity_store"]["default"]["params"]
        self.assertEqual(es_def["hosts"], "${ES_HOSTS}")
        self.assertEqual(es_def["index"], "${ES_FULLTEXT_INDEX_L1}")


if __name__ == "__main__":
    unittest.main()
