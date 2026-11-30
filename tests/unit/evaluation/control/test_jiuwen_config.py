import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import yaml

from template.evaluation.control.identity import _method_config_sha256
from template.evaluation.control.jiuwen_config import (
    ARMS, load_jiuwen_config, prepare_jiuwen_arms,
)


SCHEMA = """[{"entity_type":"person","entity_description":"A person",
"static_property":{"name":"Name"},"dynamic_property":{
"default_property":{"type":"string","desc":"A self-contained fact"}}}]"""


class JiuwenConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        schema = self.root / "source.json"
        schema.write_text(SCHEMA, encoding="utf-8")
        prepare_jiuwen_arms(
            Path("template/evaluation/configs/longmemeval_0804.yml"),
            schema, self.root / "arms",
        )

    def test_three_arms_have_distinct_method_identity_and_exact_boolean_flags(self):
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
            digests.add(_method_config_sha256(path))
            if st:
                for port in ("fulltext_store", "vector_store"):
                    self.assertNotEqual(memory[port]["schema_entities"]["target"], "memory")
        self.assertEqual(len(digests), 3)

    def test_rejects_schema_drift_and_component_level_override(self):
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
        for variant in variants:
            path.write_text(yaml.safe_dump(variant), encoding="utf-8")
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                load_jiuwen_config(path)

    def test_rejects_raw_llm_classifier_and_non_boolean_infer(self):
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

    def test_arm_b_has_identical_construction_configuration_to_a(self):
        def construction(arm):
            _, memory, _ = load_jiuwen_config(self.root / "arms" / f"{arm}.yml")
            memory = deepcopy(memory)
            del memory["query_parser"]["default"]["params"]["rewrite_enabled"]
            return memory

        self.assertEqual(construction("jiuwen-st"), construction("jiuwen-st-rewrite"))


if __name__ == "__main__":
    unittest.main()
