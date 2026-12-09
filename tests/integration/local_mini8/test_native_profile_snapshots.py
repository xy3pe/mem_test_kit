"""Real profile files, batch freezing and SDK configuration loading in isolated roots."""
import json
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml
from jiuwen_memory.config import Config

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "template"), str(ROOT / "local-mini8")]
from evaluation.control import console_profiles as profiles, daily_console, daily_trigger, native_profiles
from suite_config import load_suite_config


class NativeProfileSnapshots(unittest.TestCase):
    def test_switch_store_implementation_replaces_only_its_parameters(self):
        before = native_profiles.canvas_method({"globals": {"chunk_size": 1024}})
        doc = native_profiles.from_method(before)
        vector = doc["vector_store"]["default"]["params"]
        vector.update(collection="custom_collection", load_timeout=12, dim=1536)
        sibling = deepcopy(doc["vector_store"]["schema_entities"])
        after = deepcopy(before)
        after["overrides"].update({"vector_store.default.target": "pgvector", "kv_store.default.target": "sqlite"})
        changed = native_profiles.with_canvas_changes(doc, before, after)
        params = changed["vector_store"]["default"]["params"]
        self.assertFalse({"collection", "uri", "load_timeout", "consistency_level"} & params.keys())
        self.assertEqual(params["dsn"], "${MINI8_POSTGRES_DSN}")
        self.assertEqual(params["dim"], 1536)
        self.assertEqual(changed["vector_store"]["schema_entities"], sibling)
        self.assertIn("db_path", changed["kv_store"]["default"]["params"])
        self.assertNotIn("url", changed["kv_store"]["default"]["params"])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = profiles.save_system_profile(root, {"id": "pg", "name": "Postgres", "subject_id": "agent_memory",
                "method": after, "source_method": before, "native_config": doc, "preferred_model_profile_id": "default"},
                kit=ROOT)
            reopened = profiles.get_system_profile(root, plan["id"], kit=ROOT)
            self.assertEqual(reopened["native_config"], changed)
            prepared = deepcopy(changed)
            prepared["globals"]["embedder_dim"] = 768
            floating = deepcopy(changed)
            floating["vector_store"]["default"]["params"]["dim"] = "${AML_EMBED_DIM:-1024}"
            runtime = native_profiles.bind_for_evaluation(floating, prepared, root)
            self.assertEqual(runtime["vector_store"]["default"]["params"], {**params, "dim": 768})
        params["hnsw_m"] = 32
        restored = native_profiles.with_canvas_changes(changed, after, before)
        restored_params = restored["vector_store"]["default"]["params"]
        self.assertIn("collection", restored_params)
        self.assertFalse({"dsn", "table", "hnsw_m", "create_extension"} & restored_params.keys())
        self.assertEqual(restored_params["dim"], 1536)
        self.assertNotIn("db_path", restored["kv_store"]["default"]["params"])

    def test_competitor_profiles_and_tasks_keep_their_own_native_parameters(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for subject in ("resurface", "mnemotree"):
                config = daily_console.subject_catalog()[subject]["config"]
                parsed = profiles.parse_system_profile_yaml(yaml.safe_dump(config["system_params"]), subject=subject)
                plan = profiles.save_system_profile(root, {**parsed, "name":subject, "preferred_model_profile_id":"default"}, kit=ROOT)
                group = daily_console.freeze_task_config(root / subject, config, {"system_profile_name":subject})
                self.assertEqual(group["config_snapshot"]["sha256"], plan["native_sha256"])
                data = native_profiles.read_snapshot(root / subject, group["config_snapshot"])
                self.assertEqual(yaml.safe_load(data), config["system_params"])

    def test_sdk_import_canvas_save_launch_and_frozen_batch_targets(self):
        source = {"globals": {"chunk_size": 777}, "llm": {"research": {
            "target": "openai", "params": {"llm_model": "original", "llm_api_key": "${TEST_LLM_KEY:-}"}}},
            "query_parser": {"default": {"target": "simple", "params": {"llm": "research"}}}}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = []
            for mode in ("sdk", "mcp"):
                parsed = profiles.parse_system_profile_yaml(yaml.safe_dump(source), access_mode=mode)
                method = deepcopy(parsed["method"])
                method["overrides"]["globals.chunk_size"] = 456
                plan = profiles.save_system_profile(root, {**parsed, "id": mode, "name": mode, "method": method,
                                                          "preferred_model_profile_id": "default"}, kit=ROOT)
                index = root / "system-profiles" / (mode + ".json")
                data = json.loads(index.read_text())
                self.assertFalse({"native_config", "method", "source_method", "canvas_selection"} & data.keys())
                path = index.with_suffix("") / (data["native_sha256"] + ".yml")
                restored = profiles.get_system_profile(root, mode)
                self.assertEqual(profiles.system_profile_yaml(restored), path.read_text())
                context = Config.from_yaml(str(path)).context()
                self.assertEqual(context.globals["chunk_size"], 456)
                self.assertEqual(context.lookup("llm", "research").params["llm_model"], "original")
                model = profiles.list_model_profiles(root, kit=ROOT)[0]
                cfg = profiles.compile_profile_to_console_config(restored, model, sample=daily_console.DEFAULT["sample"])
                cfg = daily_console.config_from_json(cfg)
                items.append({"id":mode, "config_group":mode, "name":mode, "config":cfg,
                              "profile_metadata":profiles.profile_metadata_for_target(plan, model)})
                single = daily_console.freeze_task_config(root / mode / "run", cfg, items[-1]["profile_metadata"])
                ref = single["config_snapshot"]
                self.assertEqual(ref["sha256"], data["native_sha256"])
                self.assertEqual(single["profile_details"]["access_mode"], mode)
                self.assertEqual(single["profile_details"]["daily_routine"], plan["daily_routine"])
                self.assertEqual(single["profile_details"]["roles"]["embedding"]["dimensions"],
                                 model["roles"]["embedding"]["dimensions"])
                for role in single["profile_details"]["roles"].values():
                    self.assertLessEqual(role.keys(), {"model", "enabled", "dimensions", "reasoning_effort", "dialect"})
                self.assertEqual((root / mode / "run" / ref["file"]).read_bytes(), path.read_bytes())
            suite_path = daily_trigger._materialize_routine_suite(root / "batch", ROOT, items)
            suite = load_suite_config(suite_path, env={})
            for target in suite.targets:
                plan = profiles.get_system_profile(root, target.id)
                plan["name"] = "renamed"
                plan["native_config"]["llm"]["research"]["params"]["llm_model"] = "changed"
                profiles.save_system_profile(root, plan, profile_id=target.id, kit=ROOT)
                out = root / "batch" / target.id
                ref, doc = native_profiles.target_snapshot(target, out, {},
                    copy_from=suite_path.parent / "snapshots" / target.id)
                self.assertEqual(ref["name"], target.id)
                self.assertEqual(doc["query_parser"]["default"]["params"]["llm"], "research")
                prepared = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_bytes())["memory_api"]
                runtime = Config.from_dict(native_profiles.bind_for_evaluation(doc, prepared, root)).context()
                self.assertEqual(runtime.lookup("llm", "research").params["llm_model"], "original")
                self.assertEqual(runtime.globals["chunk_size"], 456)
                (out / ref["file"]).write_text("globals: {}")
                with self.assertRaisesRegex(ValueError, "校验失败"):
                    native_profiles.target_snapshot(target, out, {})

    def test_legacy_index_and_history_migrate_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = profiles.validate_system_profile({"id":"original", "name":"历史方案",
                "method":{"base_preset":"baseline_top50", "access_mode":"mcp"}})
            path = root / "system-profiles/original.json"
            path.parent.mkdir()
            payload["history"] = [{"revision":1, "method":{**payload["method"], "engine":"agent"}}]
            path.write_text(json.dumps(payload))
            migrated = profiles.get_system_profile(root, "original")
            index = json.loads(path.read_text())
            self.assertNotIn("method", index)
            self.assertNotIn("method", index["history"][0])
            old = native_profiles.load(path.with_suffix(""), index["history"][0]["native_sha256"])
            self.assertEqual(old["engine"]["default"]["target"], "agent")
            self.assertEqual(migrated["method"]["access_mode"], "mcp")
            contents = path.read_bytes()
            self.assertEqual(profiles.get_system_profile(root, "original"), migrated)
            self.assertEqual(path.read_bytes(), contents)

    def test_existing_sdk_routine_keeps_native_connection_and_dimension(self):
        from evaluation.control.console_sdk_profile import EXAMPLE
        doc = deepcopy(EXAMPLE)
        doc["globals"].update(embedder_dim=1536, embedder_base_url="http://localhost:9000/v1")
        for spec in doc["vector_store"].values():
            spec["params"]["dim"] = 1536
        plan = profiles._profile_from_legacy_task_doc({"id":"existing", "config":{
            "name":"原有方案", "sdk_profile":doc, "infer":True}})
        restored = yaml.safe_load(profiles.system_profile_yaml(plan))
        self.assertEqual(restored["globals"]["embedder_base_url"], "http://localhost:9000/v1")
        self.assertEqual(restored["globals"]["embedder_dim"], 1536)
        self.assertEqual(restored["vector_store"]["default"]["params"]["dim"], 1536)

    def test_native_baseline_top50_binds_dedup_and_merge_stage_llms_without_echo(self):
        """Regression for 2026-12-08_15-08-56: native orchestrating -> orchestrating_evaluation must bind dedup/merge LLMs."""
        prepared = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_bytes())["memory_api"]
        native_doc = native_profiles.from_method({"base_preset": "baseline_top50"})
        self.assertEqual(native_doc["evolver"]["default"]["target"], "orchestrating")

        bound = native_profiles.bind_for_evaluation(native_doc, prepared, ROOT)
        evolver = bound["evolver"]["default"]
        self.assertEqual(evolver["target"], "orchestrating_evaluation")
        self.assertEqual(evolver["params"]["dedup_single_llm"], "dedup")
        self.assertEqual(evolver["params"]["dedup_batch_llm"], "dedup_batch")
        self.assertEqual(evolver["params"]["merge_llm"], "merge")
        self.assertEqual(bound["classifier"]["default"]["params"]["llm"], "classify")
        self.assertEqual(bound["query_parser"]["default"]["params"]["llm"], "rewrite")
        self.assertEqual(bound["llm"]["dedup"]["target"], "evaluation_llm")
        self.assertEqual(bound["llm"]["dedup"]["params"]["stage"], "dedup.single")
        self.assertEqual(bound["llm"]["dedup_batch"]["params"]["stage"], "dedup.batch")
        self.assertEqual(bound["llm"]["merge"]["params"]["stage"], "merge")

        # Custom evolver LLM must be preserved across all three stage slots.
        custom_doc = deepcopy(native_doc)
        custom_doc["llm"]["custom_evo"] = {"target": "openai", "params": {"llm_model": "custom-evo-model"}}
        custom_doc["evolver"]["default"]["params"]["llm"] = "custom_evo"
        custom_bound = native_profiles.bind_for_evaluation(custom_doc, prepared, ROOT)
        self.assertEqual(custom_bound["evolver"]["default"]["params"]["dedup_single_llm"], "custom_evo")
        self.assertEqual(custom_bound["evolver"]["default"]["params"]["dedup_batch_llm"], "custom_evo")
        self.assertEqual(custom_bound["evolver"]["default"]["params"]["merge_llm"], "custom_evo")
        self.assertEqual(custom_bound["llm"]["custom_evo"]["params"]["llm_model"], "custom-evo-model")

        # Validator fails closed if any stage binding is missing or points to echo.
        broken = deepcopy(bound)
        del broken["evolver"]["default"]["params"]["dedup_single_llm"]
        with self.assertRaisesRegex(ValueError, "dedup_single_llm"):
            native_profiles.validate_evaluation_memory_bindings(broken)

        echo_broken = deepcopy(bound)
        echo_broken["evolver"]["default"]["params"]["merge_llm"] = "echo"
        with self.assertRaisesRegex(ValueError, "echo"):
            native_profiles.validate_evaluation_memory_bindings(echo_broken)

        extractor_broken = deepcopy(bound)
        extractor_broken["extractor"]["default"]["params"].pop("llm", None)
        with self.assertRaisesRegex(ValueError, "extractor.default.params.llm"):
            native_profiles.validate_evaluation_memory_bindings(extractor_broken)
