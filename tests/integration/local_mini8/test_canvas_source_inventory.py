"""Audit the bundled inventory and, when supplied, its original Atlas and SUT checkout."""
import ast
import json
import os
import subprocess
import unittest
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from template.evaluation.control import canonical_method_profile, console_profiles, console_sdk_profile as sdk, sut_schema


class CanvasInventoryTests(unittest.TestCase):
    def test_inventory_rows_reference_real_canvas_components(self):
        catalog = canonical_method_profile.catalog()
        nodes = {n["id"] for n in catalog["sdk_canvas"]["nodes"]}
        inventory = catalog["feature_inventory"]
        self.assertEqual(inventory["revision"], sut_schema.REFERENCE_REVISION)
        self.assertEqual(len(inventory["features"]), 200)
        self.assertEqual(len(inventory["operations"]), 44)
        self.assertEqual(len(inventory["implementations"]), 79)
        for name, key, status, node in inventory["features"]:
            with self.subTest(name=name):
                self.assertTrue(name and key and status)
                if node:
                    self.assertIn(node, nodes)

    @unittest.skipUnless(os.getenv("CANVAS_AUDIT_SUT") and os.getenv("CANVAS_AUDIT_ATLAS"), "requires source inputs")
    def test_inventory_matches_source_commit_and_atlas(self):
        sut = Path(os.environ["CANVAS_AUDIT_SUT"])
        inventory = canonical_method_profile.catalog()["feature_inventory"]
        self.assertEqual(subprocess.check_output(["git", "-C", str(sut), "rev-parse", "HEAD"], text=True).strip(),
                         inventory["revision"])
        text = Path(os.environ["CANVAS_AUDIT_ATLAS"]).read_text()
        atlas = json.loads(text.split('<script id="atlas-data" type="application/json">', 1)[1].split('</script>', 1)[0])
        for section, rows in (("features", inventory["features"]), ("base", inventory["operations"])):
            self.assertEqual([[r["name"], r["key"]] for r in atlas[section]], [r[:2] for r in rows])
        namespaces, targets = {}, defaultdict(set)
        for path in (sut / "jiuwen_memory").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ClassDef):
                    for item in node.body:
                        if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant) and any(
                                isinstance(key, ast.Name) and key.id == "TOP_NAME" for key in item.targets):
                            namespaces[node.name] = item.value.value
                for dec in getattr(node, "decorator_list", []):
                    if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and
                            dec.func.attr == "register" and isinstance(dec.func.value, ast.Name) and
                            dec.args and isinstance(dec.args[0], ast.Constant)):
                        targets[dec.func.value.id].add(dec.args[0].value)
        self.assertEqual({namespaces[p]: sorted(v) for p, v in targets.items() if p in namespaces},
                         {p: sorted(values[1:]) for p, values in inventory["implementations"].items()})
        reads = sut_schema.source_parameter_reads(sut, inventory["revision"])["parameters"]
        self.assertIn("associator_entity_match_threshold", reads)

    @unittest.skipUnless(os.getenv("CANVAS_AUDIT_SUT"), "requires the original SUT workflow templates")
    def test_every_switch_survives_storage_yaml_and_native_assembly(self):
        sut = Path(os.environ["CANVAS_AUDIT_SUT"])
        specs = sut_schema.load_sut_schema(sut)["parameters"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            roles = deepcopy(console_profiles.list_model_profiles(root)[0]["roles"])
            roles["reranker"].update(enabled=True, model="fixture", base_url="http://127.0.0.1:9911/v1",
                                     dialect="cohere", ssl_verify=False)
            model = console_profiles.save_model_profile(root, {"name": "离线核对", "roles": roles})
            for key, field in specs.items():
                if field["type"] != "boolean":
                    continue
                for value in (True, False):
                    overrides = {key: value}
                    if targets := field.get("targets"):
                        owner = key.split(".params.")[0] if ".params." in key else field["owner"]
                        overrides[owner + ".target"] = targets[0]
                        if targets[0] == "schema_orchestrating":
                            overrides["globals.schema_enabled"] = True
                    if "schema_temporal_" in key:
                        overrides["globals.schema_enabled"] = True
                    if key in ("globals.schema_temporal_force_enabled", "globals.evaluation_include_undated",
                               "globals.evaluation_temporal_include_archived"):
                        overrides.update({"globals.schema_temporal_enabled": True, "globals.schema_enabled": True})
                    if key == "globals.memory_consolidation.enabled":
                        overrides["globals.write_document"] = True
                    for mode in ("sdk", "mcp"):
                        with self.subTest(key=key, mode=mode, value=value):
                            plan = console_profiles.save_system_profile(root, {
                                "name": "矩阵样例", "preferred_model_profile_id": model["id"], "method": {
                                    "base_preset": "baseline_top50", "access_mode": mode, "overrides": overrides,
                                },
                            }, sut=sut, extra_specs=specs)
                            saved = console_profiles.get_system_profile(root, plan["id"])
                            parsed = console_profiles.parse_system_profile_yaml(console_profiles.system_profile_yaml(saved))
                            restored = console_profiles.validate_system_profile(parsed, extra_specs=specs)
                            self.assertEqual(restored["config_fingerprint"], saved["config_fingerprint"])
                            native = console_profiles.check_profile_configuration(root, restored, sut=sut, extra_specs=specs)
                            memory = native["memory_api"]
                            if key.startswith("globals.policies."):
                                policy = sdk.canvas_features._POLICIES[key.split(".")[-1]]
                                self.assertEqual(memory["globals"]["policies"][policy], str(value).lower())
                            else:
                                for part in key.split("."):
                                    memory = memory[part]
                                self.assertIs(memory, value)
