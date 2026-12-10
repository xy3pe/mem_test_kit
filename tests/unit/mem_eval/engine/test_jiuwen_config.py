"""Unit tests for ``mem_eval.engine.jiuwen_config`` feature arm materialization and validation."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import yaml

from mem_eval.engine import jiuwen_config
from mem_eval.engine.identity import method_config_sha256
from mem_eval.engine.jiuwen_config import ARMS, load_jiuwen_config, prepare_jiuwen_arms

ROOT = Path(__file__).resolve().parents[4]
BASE_SUITE_CONFIG = ROOT / "configs/suites/longmemeval_0804.yml"
_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

SCHEMA = (
    '[{"entity_type":"person","entity_description":"A person",'
    '"static_property":{"name":"Name"},"dynamic_property":{'
    '"default_property":{"type":"string","desc":"A self-contained fact"}}}]'
)


def _expand_env_placeholders(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        value = os.environ.get(name)
        if value is not None:
            return value
        return default if default is not None else match.group(0)

    return _ENV_VAR_PATTERN.sub(_replace, text)


def _offline_load_schema_types(schema_path: Path) -> list[Any]:
    parsed = json.loads(schema_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, list):
        raise ValueError("entity schema must be a JSON array")
    return [item for item in parsed if isinstance(item, dict) and item.get("entity_type")]


def _offline_load_yaml_layer(path: str | Path) -> dict[str, Any]:
    raw_text = Path(path).read_text(encoding="utf-8")
    loaded = yaml.safe_load(_expand_env_placeholders(raw_text))
    if not isinstance(loaded, dict):
        raise ValueError("memory config layer must be a mapping")
    return loaded


class _OfflineJiuwenConfig:
    """Minimal stand-in for ``jiuwen_memory.config.config.Config`` when SUT is uninstalled."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = deepcopy(payload)

    def context(self) -> SimpleNamespace:
        return SimpleNamespace(globals=dict(self._payload.get("globals", {})))


def _offline_build_jiuwen_config(config_payload: dict[str, Any]) -> _OfflineJiuwenConfig:
    return _OfflineJiuwenConfig(config_payload)


class JiuwenConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        for target, fake in (
            ("_load_schema_types", _offline_load_schema_types),
            ("_load_yaml_layer", _offline_load_yaml_layer),
            ("_build_jiuwen_config", _offline_build_jiuwen_config),
        ):
            patcher = patch.object(jiuwen_config, target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        schema = self.root / "source.json"
        schema.write_text(SCHEMA, encoding="utf-8")
        prepare_jiuwen_arms(BASE_SUITE_CONFIG, schema, self.root / "arms")

    def test_three_arms_have_distinct_method_identity_and_exact_boolean_flags(self) -> None:
        digests = set()
        for arm, (st, rewrite) in ARMS.items():
            path = self.root / "arms" / f"{arm}.yml"
            config, memory, name = load_jiuwen_config(path)
            self.assertEqual(name, arm)
            self.assertIs(memory["globals"]["add_infer"], st)
            self.assertIs(memory["globals"]["schema_enabled"], st)
            self.assertIs(memory["globals"]["schema_temporal_enabled"], st)
            self.assertIs(memory["query_parser"]["default"]["params"]["rewrite_enabled"], rewrite)
            self.assertNotIn("add_infer", config.context().globals)
            digests.add(method_config_sha256(path))
            if st:
                for port in ("fulltext_store", "vector_store"):
                    self.assertNotEqual(memory[port]["schema_entities"]["target"], "memory")
        self.assertEqual(len(digests), 3)

    def test_rejects_schema_drift_and_component_level_override(self) -> None:
        path = self.root / "arms/jiuwen-st.yml"
        original = yaml.safe_load(path.read_text(encoding="utf-8"))
        variants = []
        variant = deepcopy(original)
        variant["memory_api"]["retriever"]["default"]["params"]["schema_temporal_enabled"] = False
        variants.append(variant)
        variant = deepcopy(original)
        variant["memory_api"]["vector_store"]["schema_entities"] = {"target": "memory"}
        variants.append(variant)
        variant = deepcopy(original)
        variant["entity_schema_sha256"] = "0" * 64
        variants.append(variant)
        for candidate in variants:
            path.write_text(yaml.safe_dump(candidate), encoding="utf-8")
            with self.subTest(variant=candidate), self.assertRaises(ValueError):
                load_jiuwen_config(path)

    def test_rejects_raw_llm_classifier_and_non_boolean_infer(self) -> None:
        path = self.root / "arms/jiuwen-raw.yml"
        original = yaml.safe_load(path.read_text(encoding="utf-8"))
        for value in (None, 0, 1, [], "yes", "FALSE"):
            variant = deepcopy(original)
            variant["memory_api"]["globals"]["add_infer"] = value
            path.write_text(yaml.safe_dump(variant), encoding="utf-8")
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_jiuwen_config(path)
        original["memory_api"]["classifier"]["default"]["target"] = "llm"
        path.write_text(yaml.safe_dump(original), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no-LLM"):
            load_jiuwen_config(path)

    def test_arm_b_has_identical_construction_configuration_to_a(self) -> None:
        def construction(arm: str) -> dict[str, Any]:
            _, memory, _ = load_jiuwen_config(self.root / "arms" / f"{arm}.yml")
            cloned = deepcopy(memory)
            del cloned["query_parser"]["default"]["params"]["rewrite_enabled"]
            return cloned

        self.assertEqual(construction("jiuwen-st"), construction("jiuwen-st-rewrite"))


if __name__ == "__main__":
    unittest.main()
