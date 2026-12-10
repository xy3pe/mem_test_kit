"""Local console boundaries, using temporary tasks and the actual runner configuration."""

import http.client
import json
import subprocess
import sys
import threading
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "local-mini8"), str(ROOT / "template")]
import console
import run as daily_run
from evaluation.control import canonical_method_profile as methods
from evaluation.control import console_profiles as profiles
from evaluation.control import daily_console as tasks
from evaluation.control import console_environment as envs
from evaluation.control import memory_overrides as memory
from evaluation.control import console_sdk_profile as sdk
from evaluation.control.sut_schema import load_sut_schema
from suite_config import load_suite_config


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = deepcopy(tasks.DEFAULT)

    def test_mcp_canvas_mode_is_frozen_and_old_configs_use_sdk(self):
        old = dict(self.cfg)
        old.pop("access_mode")
        self.assertEqual(tasks.config_from_json(old)["access_mode"], "sdk")
        with self.assertRaisesRegex(ValueError, "画布"):
            tasks.config_from_json({**old, "access_mode": "mcp"})
        with self.assertRaisesRegex(ValueError, "接入"):
            tasks.config_from_json({**old, "access_mode": "other"})
        profile = deepcopy(sdk.EXAMPLE)
        profile["globals"]["rerank_enabled"] = False
        cfg = tasks.create(self.root, {**old, "sdk_profile": profile, "access_mode": "mcp"})["config"]
        target = load_suite_config(tasks.write_suite(self.root, ROOT, cfg), env={}).targets[0]
        self.assertEqual(target.system_params["access_mode"], "mcp")
        self.assertEqual(json.loads((self.root / "sdk-profile.json").read_bytes())["profile"], profile)

    def test_canvas_owns_every_sdk_field_and_resolves_dependencies(self):
        graph = sdk.catalog()
        nodes = {n["id"]: n for n in graph["nodes"]}
        keys = [field["key"] for node in nodes.values() for field in node["fields"]]
        self.assertCountEqual(keys, sdk.BASE.keys())
        for node in nodes.values():
            if node.get("target"):
                self.assertEqual(node["target"], node["id"] + ".target")
                self.assertIn(node["target"], {field["key"] for field in node["fields"]})
            if node.get("gate"):
                self.assertIs(type(sdk.BASE[node["gate"]]), bool)
        for edge in graph["edges"]:
            self.assertIn(edge["source"], nodes)
            self.assertIn(edge["dest"], nodes)
            for key in edge.get("when", {}):
                self.assertIn(key, sdk.BASE)
        edges = {(e["source"], e["dest"]): e for e in graph["edges"]}
        rank = edges["retriever.default", "reranker.default"]
        self.assertEqual(rank["when"], {"globals.rerank_enabled": True})
        self.assertIn(("temporal", "vector_store.schema_entities"), edges)
        self.assertIn(("query_parser.default", "llm.rewrite"), edges)
        self.assertIn("retriever.default.params.schema_temporal_entity_top_k",
                      [f["key"] for f in nodes["temporal"]["fields"]])

    def _assemble_canvas_method(self, mode, overrides, *, method=None):
        base = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text())["memory_api"]
        system = profiles.save_system_profile(self.root, {"name": "关联器验证", "preferred_model_profile_id": "default", "method": method or {
            "base_preset": "baseline_top50", "access_mode": mode, "overrides": overrides}}, kit=ROOT)
        model = profiles.list_model_profiles(self.root, kit=ROOT)[0]
        fields = profiles.compile_profile_to_console_config(system, model, sample=self.cfg["sample"])
        if "sdk_profile" not in fields:
            return methods.compile_canonical_to_memory_api(base, fields["canonical_profile"])["memory_api"]
        examples = self.root / "examples"
        examples.mkdir(exist_ok=True)
        (examples / sdk.SCHEMAS[0]).write_text("[]")
        cfg = tasks.create(self.root, fields)["config"]
        target = load_suite_config(tasks.write_suite(self.root, ROOT, cfg), env={}).targets[0]
        snapshot = json.loads((self.root / "sdk-profile.json").read_text())
        return sdk.assemble(base, snapshot["profile"], snapshot["bindings"], target, self.root)["memory_api"]

    def test_evolver_uses_the_associator_edited_on_the_canvas(self):
        key = "associator.default.params.associator_deep_discovery"
        for mode, entities in (("sdk", False), ("sdk", True), ("mcp", False)):
            with self.subTest(mode=mode, entities=entities):
                memory = self._assemble_canvas_method(mode, {"globals.entity_enabled": entities, key: False})
                name = memory["evolver"]["default"]["params"].get("associator")
                self.assertEqual(name, "default")
                instance = memory["associator"][name]
                self.assertEqual(instance["target"], "llm")
                self.assertEqual(instance["params"]["llm"], "associate")
                self.assertIs(instance["params"]["associator_deep_discovery"], False)
        unedited = self._assemble_canvas_method("mcp", {})
        self.assertNotIn("associator", unedited["evolver"]["default"]["params"])

    def test_portable_yaml_drives_native_chunker_and_temporal_request(self):
        from datetime import UTC, datetime
        from jiuwen_memory.common.chunker.base import ChunkerProducer
        from jiuwen_memory.common.chunker.chunker_impl import recursive_chunker
        from jiuwen_memory.common.type_def import LifecycleState
        from jiuwen_memory.config.context import AssemblyContext
        from jiuwen_memory.retrieval.schema_temporal.model import (
            EventTimePrecision, SchemaPropertyEntry, SchemaTemporalQuery, TemporalEntity,
        )
        from evaluation.sut.schema_temporal import method_query_extensions

        in_2020 = datetime(2020, 1, 1, tzinfo=UTC)
        entity = TemporalEntity("ada")
        entity.add(SchemaPropertyEntry(
            unit_id="u1", entity_id="ada", property_name="city", value="Paris", event_time=in_2020,
            event_precision=EventTimePrecision.YEAR, event_start=in_2020, event_end=datetime(2021, 1, 1, tzinfo=UTC),
            message_time=in_2020, ingest_time=in_2020, valid_from=None, valid_to=None, lifecycle=LifecycleState.ARCHIVED,
        ))
        for mode in ("sdk", "mcp"):
            profile = profiles.save_system_profile(self.root, {"name": "原生组件", "preferred_model_profile_id": "default", "method": {
                "base_preset": "schema_temporal", "access_mode": mode, "engine": "cloud", "overrides": {
                    "chunker.default.target": "recursive", "engine.default.params.default_message_type": "audit",
                    "engine.default.params.mode_evolvers": {"forget": {"evolver": "default"}},
                    "globals.evaluation_temporal_mode": "range",
                    "globals.evaluation_temporal_include_archived": True,
                    "globals.evaluation_temporal_fallback_policy": "full_timeline"}}}, kit=ROOT)
            method = profiles.parse_system_profile_yaml(profiles.system_profile_yaml(profile))["method"]
            memory = self._assemble_canvas_method(mode, method["overrides"], method=method)
            context = AssemblyContext.from_dict(memory)
            chunker = ChunkerProducer.build_named("default", context)
            self.assertIsInstance(chunker, recursive_chunker.RecursiveChunker)
            self.assertTrue(chunker.chunk("A complete sentence.", "sample"))
            self.assertEqual(memory["engine"]["default"]["params"]["default_message_type"], "audit")
            native = profiles.check_profile_configuration(self.root, profile, kit=ROOT, sut=self.root)
            preview = yaml.safe_load(yaml.safe_dump(native))["memory_api"]
            self.assertEqual(preview["engine"]["default"], memory["engine"]["default"])
            self.assertEqual(preview["chunker"], memory["chunker"])
            self.assertEqual(memory["engine"]["default"]["params"]["mode_evolvers"], {"forget": {"evolver": "default"}})
            query = method_query_extensions("Where did Ada live in 2023?", preview["globals"])["schema_temporal"]
            view = entity.event_filtered(SchemaTemporalQuery.from_mapping(query))
            self.assertTrue(view.fallback_used)
            self.assertEqual([r.value for r in view.properties["city"]], ["Paris"])
            for control in ({"include_archived": False}, {"fallback_policy": "none"}):
                without = SchemaTemporalQuery.from_mapping({**query, **control})
                self.assertFalse(entity.event_filtered(without).properties)

    def test_canvas_thresholds_reach_their_native_components(self):
        thresholds = {"constructor.default.params.entity_semantic_match_threshold": 0.84,
                      "associator.default.params.associator_similarity_threshold": 0.65,
                      "associator.default.params.associator_keyword_jaccard_threshold": 0.21,
                      "associator.default.params.associator_entity_match_threshold": 0.73}
        specs = load_sut_schema(None)["parameters"]
        for key in thresholds:
            spec = specs[key]
            self.assertEqual(spec["owner"], key.rsplit(".params.", 1)[0])
            self.assertEqual(spec["type"], "number")
        for mode in ("sdk", "mcp"):
            overrides = {"globals.entity_enabled": True, **thresholds}
            resolved = methods.resolve_canonical_method({"access_mode": mode, "overrides": overrides})
            imported = methods.canonical_from_full_yaml(resolved["full_yaml"], access_mode=mode)
            memory = self._assemble_canvas_method(mode, imported["canonical"]["overrides"])
            flat = dict(sdk.flatten(memory))
            for key, value in thresholds.items():
                with self.subTest(mode=mode, key=key):
                    self.assertEqual(flat[key], value)

    def test_inherited_embedding_dimension_matches_selected_model_in_both_modes(self):
        roles = deepcopy(profiles.list_model_profiles(self.root, kit=ROOT)[0]["roles"])
        roles["embedding"]["dimensions"] = 1536
        model = profiles.save_model_profile(self.root, {"name": "1536", "roles": roles}, kit=ROOT)
        examples = self.root / "examples"
        examples.mkdir(exist_ok=True)
        (examples / sdk.SCHEMAS[0]).write_text("[]")
        for mode in ("sdk", "mcp"):
            plan = profiles.save_system_profile(self.root, {"name": mode, "preferred_model_profile_id": model["id"],
                "method": {"base_preset": "baseline_top50", "access_mode": mode, "overrides": {
                    "embedder.default.target": "openai",
                }}}, kit=ROOT, sut=self.root)
            memory = profiles.check_profile_configuration(self.root, plan, kit=ROOT, sut=self.root)["memory_api"]
            self.assertEqual(memory["embedder"]["default"]["target"], "evaluation_embedding")
            self.assertEqual(memory["globals"]["embedder_dim"], 1536)
            for store in memory["vector_store"].values():
                self.assertEqual(store["params"]["dim"], 1536)

    def test_sdk_profile_roundtrip_and_runtime_bindings(self):
        original = (ROOT / "infra/competition_search_concurrency/simulation/runtime/memory.open-source.yml").read_text()
        profile = sdk.convert({"yaml": original})["profile"]
        self.assertEqual(len(dict(sdk.flatten(profile))), 124)
        rank = profile["reranker"]["default"]["params"]
        rank.update(reranker_base_url="http://localhost:8000/v1", reranker_model="local-rerank")
        profile["retriever"]["default"]["params"]["schema_temporal_entity_top_k"] = 13
        cfg = tasks.create(self.root, {**self.cfg, "sdk_profile": profile})["config"]
        self.assertTrue(cfg["infer"])
        self.assertEqual(sdk.convert({"yaml": sdk.convert({"profile": cfg["sdk_profile"]})["yaml"]})["profile"], profile)
        target = load_suite_config(tasks.write_suite(self.root, ROOT, cfg), env={}).targets[0]
        public = json.loads((self.root / "sdk-profile.json").read_text())
        self.assertEqual(target.system_params["sdk_profile_digest"], sdk.digest(public))
        base = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text())
        (self.root / "examples").mkdir()
        (self.root / "examples" / sdk.SCHEMAS[0]).write_text("[]")
        prepared = sdk.assemble(base["memory_api"], profile, public["bindings"], target, self.root)
        m = prepared["memory_api"]
        self.assertEqual(m["extractor"]["default"]["params"]["schema_batch_size"], 10)
        self.assertEqual(m["extractor"]["default"]["params"]["extractor_max_attempts"], 1)
        self.assertEqual(m["evolver"]["default"]["target"], "schema_orchestrating")
        self.assertTrue(m["globals"]["schema_temporal_force_enabled"])
        self.assertEqual(m["retriever"]["default"]["params"]["schema_temporal_entity_top_k"], 13)
        self.assertEqual(m["reranker"]["default"]["params"]["reranker_model"], "local-rerank")
        self.assertEqual(m["fulltext_store"]["schema_entities"]["params"]["index"], "${ES_FULLTEXT_INDEX_L0}")
        self.assertEqual(m["entity_store"]["default"]["params"]["index"], "${ES_FULLTEXT_INDEX_L1}")
        anonymous = deepcopy(profile)
        anonymous["globals"].update(llm_api_key="", embedder_api_key="")
        anonymous["reranker"]["default"]["params"]["reranker_api_key"] = ""
        built = sdk.assemble(base["memory_api"], anonymous, public["bindings"], target, self.root)["memory_api"]
        self.assertEqual(built["globals"]["llm_api_key"], "no-auth")
        self.assertEqual(built["globals"]["embedder_api_key"], "no-auth")
        self.assertEqual(built["reranker"]["default"]["params"]["reranker_api_key"], "no-auth")
        for key, bad in [("globals.llm_api_key", "raw-credential"), ("globals.embedder_model", "${PATH}"),
                         ("vector_store.default.params.dim", 16), ("globals.vector_enabled", 1)]:
            broken = deepcopy(profile)
            sdk.put(broken, key, bad)
            with self.subTest(key=key), self.assertRaises(ValueError):
                sdk.validate(broken)
        with self.assertRaisesRegex(ValueError, "kv_store"):
            sdk.bind(profile, cfg, {"AML_REDIS_URL": "redis://user:password@redis.example/0"})
        with self.assertRaises(ValueError):
            sdk.convert({"yaml": original + "\nglobals: {}\n"})

    def test_subject_drafts_and_suite_use_only_the_selected_method(self):
        subjects = tasks.defaults()["subjects"]
        legacy = {key: val for key, val in self.cfg.items() if key not in ("subject_id", "environment")}
        self.assertEqual(tasks.config_from_json(legacy)["subject_id"], "agent_memory")
        self.assertEqual(tasks.config_from_json(legacy)["environment"], self.cfg["environment"])
        for subject in ("resurface", "mnemotree"):
            cfg = deepcopy(subjects[subject]["config"])
            cfg["system_params"]["batch_size"] = 8
            saved = tasks.create(self.root, cfg)
            self.assertEqual(tasks.inspect_task(self.root / saved["id"])["config"], cfg)
            suite = load_suite_config(tasks.write_suite(self.root, ROOT, cfg), env={})
            prep, target = suite.targets
            self.assertEqual(target.subject_id, subject)
            self.assertEqual(target.system_params["batch_size"], 8)
            self.assertEqual(prep.sampling_config, target.sampling_config)
            self.assertEqual(prep.subject_type, "agent_memory")
            self.assertNotIn("memory_overrides", target.system_params)
            with self.assertRaises(ValueError):
                tasks.config_from_json({**cfg, "infer": True})
        cfg["system_params"]["chunk_overlap"] = cfg["system_params"]["chunk_size"]
        with self.assertRaises(ValueError):
            tasks.config_from_json(cfg)

    def test_competitor_uses_frozen_inputs_and_its_own_score_and_report(self):
        for subject, profile in (("resurface", "daily"), ("mnemotree", "competitors")):
            cfg = tasks.defaults()["subjects"][subject]["config"]
            cfg["environment"]["python_env"] = profile
            task = tasks.create(self.root, cfg)
            folder = self.root / task["id"]
            task.update(status="running", sut_revision="a" * 40)
            tasks.write_json(folder / "task.json", task)
            def stage(cmd, **kwargs):
                if "prepare" in cmd:
                    frozen = Path(cmd[cmd.index("prepare") + 1])
                    frozen.mkdir()
                    tasks.write_json(frozen / "mini8-selection-manifest.json", {"sources": {"one": {"query_count": 1}}})
                else:
                    self.assertEqual(cmd[cmd.index("--frozen-dir") + 1], str(folder / "frozen"))
                    if Path(cmd[2]).name == "score.py":
                        dest = Path(cmd[cmd.index("--out") + 1])
                        dest.mkdir(exist_ok=True)
                        tasks.write_json(dest / "daily_eval_report.json", {"3_question_results_and_accuracy": {
                            "overall_accuracy": {"succeeded_questions": 1, "overall_mean_score_percent": 80}}})
                        (dest / "daily_eval_report.html").write_text("<p>Fixture</p>")
                return subprocess.CompletedProcess(cmd, 0)
            with patch.object(tasks.subprocess, "run", side_effect=stage) as run:
                self.assertEqual(tasks.execute(folder, ROOT, self.root, self.root), 0)
            self.assertEqual([Path(call.args[0][2]).name for call in run.call_args_list], ["run.py", "memory_run.py", "score.py"])
            self.assertEqual([call.args[0][0] for call in run.call_args_list],
                             [str(envs.python_path(self.root, p)) for p in ("daily", profile, "daily")])
            self.assertEqual(tasks.inspect_task(folder)["score"], 80)

    def test_version_tags_use_exact_commit(self):
        checkout = self.root / "checkout"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        git = ["git", "-C", str(checkout), "-c", "user.name=Fixture", "-c", "user.email=a@example.test"]
        def commit():
            subprocess.run(git + ["commit", "-qm", "fixture", "--allow-empty"], check=True)
            return subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
        tagged = commit()
        self.assertEqual(envs.checkout_revision(checkout), tagged)
        self.assertIsNone(envs.checkout_revision(checkout / "missing"))
        subprocess.run(git + ["tag", "v1"], check=True)
        subprocess.run(git + ["tag", "-am", "release", "release-1"], check=True)
        self.assertEqual(tasks.sut_tags(checkout, tagged), ["release-1", "v1"])
        self.assertEqual(tasks.sut_tags(checkout, commit()), [])

    def test_inspect_task_reconciles_finished_bridged_report(self):
        task = tasks.create(self.root, self.cfg)
        folder = self.root / task["id"]
        run_dir = folder / "run"
        run_dir.mkdir(exist_ok=True)
        tasks.write_json(
            run_dir / "daily_eval_report.json",
            {
                "1_test_subject": {"finished_at": "2026-12-04T07:59:00+08:00"},
                "3_question_results_and_accuracy": {
                    "overall_accuracy": {
                        "succeeded_questions": task["planned"],
                        "overall_mean_score_percent": 87.5,
                    }
                },
            },
        )
        (run_dir / "daily_eval_report.html").write_text("<html>ok</html>", encoding="utf-8")
        task.update(status="running", ended=None, completed=None, score=None, has_report=False)
        tasks.write_json(folder / "task.json", task)
        reconciled = tasks.inspect_task(folder)
        self.assertEqual(reconciled["status"], "succeeded")
        self.assertTrue(reconciled["has_report"])
        self.assertEqual(reconciled["completed"], task["planned"])
        self.assertEqual(reconciled["score"], 87.5)

    def test_cache_defaults_and_saved_tasks_have_separate_lifetimes(self):
        enabled = {"llm": True, "embedding": True}
        self.assertEqual(tasks.cache_defaults(self.root), enabled)
        self.assertEqual(list(self.root.iterdir()), [])
        legacy = {key: value for key, value in self.cfg.items() if key != "cache"}
        old = tasks.create(self.root, legacy)
        old_dir = self.root / old["id"]
        old["config"].pop("cache")
        tasks.write_json(old_dir / "task.json", old)
        tasks.update_cache_default(self.root, {"llm": False})
        updated = tasks.update_cache_default(self.root, {"embedding": False})
        self.assertEqual(updated, {"llm": False, "embedding": False})
        self.assertEqual(tasks.cache_defaults(self.root), updated)
        self.assertEqual(tasks.create(self.root, legacy)["config"]["cache"], updated)
        self.assertEqual(tasks.inspect_task(old_dir)["config"]["cache"], enabled)
        self.assertEqual(tasks.save(old_dir, legacy)["config"]["cache"], enabled)
        custom = {"llm": False, "embedding": True}
        saved = tasks.save(old_dir, {**legacy, "cache": custom})
        self.assertEqual(tasks.create(self.root, saved["config"])["config"]["cache"], custom)
        self.assertEqual(tasks.save(old_dir, legacy)["config"]["cache"], custom)
        for value in ({}, {"llm": False}, {"llm": 1, "embedding": True}, {**enabled, "extra": True}, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tasks.config_from_json({**self.cfg, "cache": value})

    def test_each_cache_switch_reaches_each_subjects_runner_policy(self):
        for spec in tasks.defaults()["subjects"].values():
            self.assertEqual(spec["config"]["cache_scope"], "shared_ro")
            for scope, expected_on in (("shared_ro", "read-only"), ("isolated", "read-write")):
                for llm in (True, False):
                    for embedding in (True, False):
                        cfg = {
                            **spec["config"],
                            "cache_scope": scope,
                            "cache": {"llm": llm, "embedding": embedding},
                        }
                        task = tasks.create(self.root, cfg)
                        suite = tasks.write_suite(self.root / task["id"], ROOT, task["config"])
                        policy = next(t.cache for t in load_suite_config(suite, env={}).targets if t.id == "console")
                        self.assertEqual(policy.llm_cache_mode, expected_on if llm else "bypass")
                        self.assertEqual(policy.embedding_cache_mode, expected_on if embedding else "bypass")

    def test_cache_usage_measures_shared_and_registered_task_databases_separately(self):
        bench = self.root / "bench"
        usage = tasks.cache_usage(self.root, bench)
        self.assertEqual(usage["shared"]["llm"], {"bytes": 0, "databases": 0})
        self.assertEqual(list(self.root.iterdir()), [])
        for directory, files in (
            (bench / "cache", {"llm-responses.sqlite3": 82, "llm-responses.sqlite3-wal": 13}),
            (self.root / tasks.create(self.root, self.cfg)["id"] / "cache", {"embedding-vectors.sqlite3": 41}),
            (self.root / tasks.create(self.root, self.cfg)["id"] / "cache",
             {"embedding-vectors.sqlite3": 9, "embedding-vectors.sqlite3-shm": 12, "unrelated": 77}),
            (self.root / "unregistered" / "cache", {"embedding-vectors.sqlite3": 50}),
        ):
            directory.mkdir(parents=True)
            for name, size in files.items():
                (directory / name).write_bytes(bytes(size))
        usage = tasks.cache_usage(self.root, bench)
        self.assertEqual(usage["shared"]["llm"], {"bytes": 95, "databases": 1})
        self.assertEqual(usage["tasks"]["embedding"], {"bytes": 62, "databases": 2})
        self.assertEqual(usage["tasks"]["llm"]["databases"], 0)
        self.assertEqual(usage["shared"]["embedding"]["databases"], 0)

    def test_environment_catalog_is_backed_by_the_bench_and_build_recipe(self):
        def install(profile, version_key):
            path = envs.python_path(self.root, profile)
            path.parent.mkdir(parents=True)
            path.touch()
            (path.parents[1] / "pyvenv.cfg").write_text(f"{version_key} = 3.12.13\n")
        install("daily", "version")
        self.assertEqual(tasks.defaults(self.root)["subjects"]["resurface"]["config"]["environment"]["python_env"], "daily")
        install("competitors", "version_info")
        data = tasks.defaults(self.root)
        catalog = data["environments"]
        self.assertEqual(catalog["machines"], ["113.47.11.30"])
        self.assertEqual({p["version"] for p in catalog["python_envs"].values()}, {"3.12.13"})
        bundle = self.cfg["environment"]["backend_image"]
        self.assertIn("image=" + bundle, (ROOT / "local-mini8/backend-up.sh").read_text().splitlines())
        self.assertEqual({c["name"]: c["version"] for c in catalog["backends"][bundle]["components"]},
                         {"Elasticsearch": "8.15.3", "Redis": "7.4-alpine", "Milvus": "v2.4.13"})
        self.assertIsNone(data["subjects"]["resurface"]["revision"])
        cfg = data["subjects"]["mnemotree"]["config"]
        self.assertEqual(cfg["environment"]["python_env"], "competitors")
        task = tasks.create(self.root, cfg)
        cfg["environment"]["python_env"] = "daily"
        self.assertEqual(tasks.save(self.root / task["id"], cfg)["config"]["environment"], cfg["environment"])
        for bad in [{"machine": "localhost"}, {"python_env": "/tmp/python"}, {"backend_image": bundle}]:
            with self.assertRaises(ValueError):
                tasks.config_from_json({**cfg, "environment": {**cfg["environment"], **bad}})
        with self.assertRaises(ValueError):
            tasks.config_from_json({**self.cfg, "environment": {**self.cfg["environment"], "python_env": "competitors"}})

    def test_overrides_reach_worker_input_and_deployment_stays_separate(self):
        self.cfg["overrides"] = {"fuser.default.params.fusion_rrf_k": 24,
                                 "retriever.default.params.rerank_enabled": True,
                                 "retriever.default.params.secondary_rank_enabled": False}
        def assembled():
            path = tasks.write_suite(self.root, ROOT, self.cfg)
            target = load_suite_config(path, env={}).targets[0]
            base = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text())
            return daily_run._apply_target_memory_config(base, target), target

        result, target = assembled()
        self.assertEqual(result["memory_api"]["fuser"]["default"]["params"]["fusion_rrf_k"], 24)
        self.assertFalse(result["memory_api"]["globals"]["add_infer"])
        self.assertIs(result["memory_api"]["retriever"]["default"]["params"]["secondary_rank_enabled"], False)
        self.assertTrue(target.sampling_config.is_file())
        self.cfg.update(workers=2, redis_port=6379)
        self.assertEqual(assembled()[0], result)
        self.cfg["overrides"] = {"fuser.default.params.fusion_rrf_k": 20}
        self.assertNotEqual(assembled()[0], result)
        for unsupported in [{"globals.llm_base_url": 2}, {"globals.chunk_size": True},
                            {"retriever.default.params.fuser": "other"}]:
            with self.assertRaises(ValueError):
                tasks.config_from_json({**self.cfg, "overrides": unsupported})

    def test_engine_is_frozen_from_draft_through_runner_and_report(self):
        base = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text())
        self.assertEqual(set(tasks.defaults()["memory_engines"]), {"in_memory", "cloud", "agent"})
        old_payload = {k: v for k, v in self.cfg.items() if k != "engine"}
        draft = tasks.create(self.root, old_payload)
        folder = self.root / draft["id"]
        self.assertEqual(draft["config"].pop("engine"), "in_memory")
        tasks.write_json(folder / "task.json", draft)
        self.assertEqual(tasks.inspect_task(folder)["config"]["engine"], "in_memory")
        for engine in ("cloud", "agent", "in_memory"):
            cfg = tasks.save(folder, {**old_payload, "engine": engine})["config"]
            copy = tasks.create(self.root, cfg)
            self.assertEqual(copy["config"]["engine"], engine)
            self.assertEqual(tasks.save(folder, old_payload)["config"]["engine"], engine)
            target = load_suite_config(tasks.write_suite(folder, ROOT, cfg), env={}).targets[0]
            api = daily_run._apply_target_memory_config(base, target)["memory_api"]
            spec = target.to_run_spec(run_date="2000-01-01", run_id="draft")
            self.assertEqual(spec["config_group"]["system_params"]["engine"], engine)
            self.assertEqual(api["engine"]["default"]["target"], engine)
            for dependency in ("ingestor", "index_builder", "retriever", "evolver"):
                self.assertEqual(api["engine"]["default"]["params"][dependency], "default")
            for store in ("kv_store", "fulltext_store", "vector_store"):
                self.assertEqual(api[store], base["memory_api"][store])
        for invalid in ("MemoryEngine", "other", None, [], 1):
            with self.subTest(engine=invalid), self.assertRaises(ValueError):
                tasks.save(folder, {**self.cfg, "engine": invalid})
        for subject in ("resurface", "mnemotree"):
            cfg = tasks.defaults()["subjects"][subject]["config"]
            with self.assertRaises(ValueError):
                tasks.config_from_json({**cfg, "engine": "agent"})
        baseline = load_suite_config(ROOT / "local-mini8/daily_suite.yml", env={}).targets[0]
        self.assertNotIn("engine", daily_run._apply_target_memory_config(base, baseline)["memory_api"])

    def test_tree_defaults_match_suite_and_no_method_changes_without_overrides(self):
        fields = list(memory.iter_settings(tasks.defaults()["memory_tree"]))
        self.assertEqual(len(fields), len({f["key"] for f in fields}))
        base = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text())
        for spec in fields:
            value = self.cfg if "." not in spec["key"] else base["memory_api"]
            for part in spec["key"].split("."):
                if part not in value:
                    break  # A source default supplied by the receiving SUT producer.
                value = value[part]
            else:
                self.assertEqual(value, spec["default"], spec["key"])
        self.assertEqual(memory.active_overrides(self.cfg), {})
        for values in [{memory.FUSION: "python"}, {memory.Q+"sanitize_enabled": 1},
                       {memory.E+"dedup_medium_similarity": 0.95},
                       {memory.S+"recency_tau_days": 0}, {memory.F+"bm25_b": float("nan")}]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                tasks.config_from_json({**self.cfg, "overrides": values})

    def test_dormant_tree_settings_survive_copy_but_only_active_values_reach_suite(self):
        opts = {memory.R+"secondary_rank_enabled": True, memory.S+"recency_tau_days": 12,
                memory.F+"fusion_rrf_k": 27, memory.F+"bm25_b": 0.3,
                memory.FUSION: "BM25_scored_fuser", memory.E+"dedup_high_similarity": 0.95}
        original = tasks.create(self.root, {**self.cfg, "overrides": opts})
        copied = tasks.create(self.root, tasks.inspect_task(self.root / original["id"])["config"])
        self.assertEqual(copied["config"]["overrides"], opts)

        def assembled(cfg):
            suite = tasks.write_suite(self.root, ROOT, cfg)
            target = load_suite_config(suite, env={}).targets[0]
            base = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text())
            return (target.system_params["memory_overrides"],
                    daily_run._apply_target_memory_config(base, target)["memory_api"])

        active, result = assembled(copied["config"])
        self.assertEqual(active, {memory.FUSION: "BM25_scored_fuser", memory.F+"bm25_b": 0.3})
        self.assertEqual(result["fuser"]["default"]["params"]["tokenizer"], "default")
        self.assertNotIn("secondary_scorer", result)
        new = {**copied["config"], "infer": True, "overrides": {**opts, memory.R+"rerank_enabled": True}}
        tasks.save(self.root / copied["id"], new)
        active, result = assembled(new)
        self.assertIn(memory.E+"dedup_high_similarity", active)
        self.assertEqual(result["retriever"]["default"]["params"]["secondary_scorer"], "default")
        self.assertEqual(result["secondary_scorer"]["default"]["params"]["recency_tau_days"], 12)
        self.assertNotIn(memory.F+"fusion_rrf_k", active)

    def test_native_fuser_reads_the_selected_algorithm_and_its_own_parameter(self):
        from jiuwen_memory.config.config import Config
        from jiuwen_memory.retrieval.bootstrap import register_operators
        from jiuwen_memory.retrieval.fuser import FuserProducer

        register_operators()
        base = yaml.safe_load((ROOT / "template/evaluation/configs/longmemeval_0804.yml").read_text())
        for strategy, key, value in [("weighted_rrf", "fusion_rrf_k", 24), ("rrf", "k", 67)]:
            payload = deepcopy(base["memory_api"])
            memory.apply_overrides(payload, {memory.FUSION: strategy, memory.F+key: value})
            fuser = FuserProducer.build_named("default", Config.from_dict(payload).context())
            self.assertEqual(fuser.explain()["strategy"], strategy)
            self.assertEqual(int(fuser.explain()["rrf_k"]), value)

    def test_sample_views_materialize_same_frozen_selection_and_preserve_preset(self):
        from evaluation.control.canonical_launcher import CanonicalSourcePaths
        from evaluation.control.console_sampling import catalog, sampling_contract

        presets = catalog()
        self.assertEqual([p["count"] for p in presets.values()], [1, 8, 390, 422, 444])
        self.assertEqual(sampling_contract(ROOT, "one"), sampling_contract(ROOT, {
            "view": "dimension", "quotas": presets["one"]["quotas"]}))
        quotas = {"timlmembench_zh": {"knowledge_update": 2}, "perltqa_zh": {"single_fact_recall": 2}}
        cfg = {**self.cfg, "sample": {"view": "dimension", "quotas": quotas}}
        saved = tasks.create(self.root, cfg)
        self.assertEqual(saved["planned"], 4)
        suite = tasks.write_suite(self.root, ROOT, saved["config"])
        target = load_suite_config(suite, env={}).targets[0]
        first = target.sampling_config.read_bytes()
        cfg["sample"]["view"] = "dataset"
        tasks.write_suite(self.root, ROOT, cfg)
        self.assertEqual(first, target.sampling_config.read_bytes())
        paths = CanonicalSourcePaths(None, None, None, None, None, ROOT / "datasets/daily-v1")
        manifest = daily_run.freeze_selection(paths, self.root / "manifest.json", sampling_path=target.sampling_config)
        self.assertEqual({src: len(s["query_ids"]) for src, s in manifest["sources"].items()},
                         {"perltqa_zh": 2, "timlmembench_zh": 2})
        self.assertTrue(manifest["selection_key"].startswith("console-subset-"))
        full_path, _ = sampling_contract(ROOT, "full")
        full = yaml.safe_load(full_path.read_text())["sampling"]
        full["sources"] = {src: full["sources"][src] for src in quotas}
        pool_path = self.root / "pool.json"
        tasks.write_json(pool_path, {"sampling": full})
        pool = daily_run.freeze_selection(paths, self.root / "pool-manifest.json", sampling_path=pool_path)
        for src, result in manifest["sources"].items():
            self.assertLess(set(result["query_ids"]), set(pool["sources"][src]["query_ids"]))
        _, smaller = sampling_contract(ROOT, {"view": "dataset", "quotas": {"perltqa_zh": {"single_fact_recall": 1}}})
        self.assertNotEqual(smaller["sampling"]["selection_key"], manifest["selection_key"])
        for invalid in [{}, {"ghost": {"single_fact_recall": 1}}, {"perltqa_zh": {}},
                        {"perltqa_zh": {"ghost": 1}}, {"perltqa_zh": {"single_fact_recall": 3}},
                        {"perltqa_zh": {"single_fact_recall": True}}]:
            with self.subTest(quotas=invalid), self.assertRaises(ValueError):
                tasks.config_from_json({**cfg, "sample": {"view": "dataset", "quotas": invalid}})

    def test_draft_lock_stale_launch_and_orphan(self):
        task = tasks.create(self.root, self.cfg)
        folder = tasks.task_dir(self.root, task["id"])
        changed = {**self.cfg, "workers": 2}
        tasks.save(folder, changed)
        with self.assertRaises(tasks.Conflict):
            tasks.start(folder, ROOT, "test", self.root, self.cfg, self.root, "revision")
        with tasks.lock_task(folder):
            with self.assertRaises(tasks.Conflict):
                tasks.save(folder, self.cfg)
            task.update(status="running")
            tasks.write_json(folder / "task.json", task)
            self.assertEqual(tasks.inspect_task(folder)["status"], "running")
        self.assertEqual(tasks.inspect_task(folder)["status"], "interrupted")
        with self.assertRaises(tasks.Conflict):
            tasks.save(folder, self.cfg)
        with self.assertRaises(FileNotFoundError):
            tasks.task_dir(self.root, "../run")

    def test_prepare_failure_never_launches_run_or_reports_success(self):
        task = tasks.create(self.root, self.cfg)
        folder = self.root / task["id"]
        task.update(status="running", sut_revision="a" * 40)
        tasks.write_json(folder / "task.json", task)
        with patch.object(tasks.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            self.assertEqual(tasks.execute(folder, ROOT, self.root, self.root), 1)
        self.assertEqual(run.call_count, 1)
        self.assertIn("prepare", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"]["MINI8_SUT_REV"], "a" * 40)
        result = tasks.inspect_task(folder)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["has_report"])
        self.assertIsNone(result["score"])

    def test_http_drafts_credentials_and_report_isolation(self):
        server = console.ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        server.task_root = server.sut = server.bench = self.root
        server.revision, server.credential = "a" * 40, "ephemeral-test-token"
        server.tags = ["v1"]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(method, path, payload=None, origin=True):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                headers = {"Content-Type": "application/json"}
                if origin:
                    headers["Origin"] = f"http://127.0.0.1:{server.server_port}"
                conn.request(method, path, None if payload is None else json.dumps(payload), headers)
                response = conn.getresponse()
                return response.status, response.read()

        self.assertEqual(request("POST", "/api/tasks", self.cfg, origin=False)[0], 403)
        memory_fields = ("engine", "classifier", "cutoff", "infer", "rewrite", "overrides")
        config = {k: self.cfg[k] for k in memory_fields}
        config.update(engine="cloud", overrides={memory.S+"recency_tau_days": 12, memory.R+"mode": "true"})
        url = "/api/memory-config/validate"
        status, body = request("POST", url, config)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), config)
        self.assertEqual(request("POST", url, config, origin=False)[0], 403)
        for invalid in ({**config, "key": "private"}, {**config, "engine": "bad"}, {**config, "cutoff": 0},
                        {**config, "overrides": {memory.E+"dedup_medium_similarity": 0.99}},
                        {k: v for k, v in config.items() if k != "infer"}):
            self.assertEqual(request("POST", url, invalid)[0], 400)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(json.loads(request("GET", "/api/explorer")[1]), {"tasks": [], "mcp": False})
        self.assertIn('id="tab-milvus"', request("GET", "/explorer")[1].decode())
        self.assertEqual(request("POST", "/api/explorer/mcp/search", {}, origin=False)[0], 403)
        self.assertEqual(request("POST", "/api/explorer/mcp/delete", {})[0], 404)
        self.assertEqual(request("GET", "/api/explorer/mcp/list")[0], 404)
        self.assertEqual(request("POST", "/api/cache-defaults", {"llm": False}, origin=False)[0], 403)
        self.assertEqual(request("GET", "/api/cache-usage")[0], 200)
        self.assertEqual(request("POST", "/api/cache-defaults", {"llm": False})[0], 200)
        self.assertEqual(json.loads(request("GET", "/api/cache-defaults")[1]), {"llm": False, "embedding": True})
        for invalid in ({}, {"llm": "false"}, {"foo": True}, {"llm": True, "embedding": True}):
            self.assertEqual(request("POST", "/api/cache-defaults", invalid)[0], 400)
        subjects = json.loads(request("GET", "/api/defaults")[1])["subjects"].values()
        self.assertTrue(all(spec["config"]["cache"] == {"llm": False, "embedding": True} for spec in subjects))
        self.assertNotIn(server.credential.encode(), request("GET", "/api/defaults")[1])
        cfg = {**self.cfg, "endpoint": "https://model.example/v1"}
        code, body = request("POST", "/api/tasks", cfg)
        self.assertEqual(code, 201)
        ident = json.loads(body)["id"]
        self.assertEqual(request("POST", f"/api/tasks/{ident}/start", {"config": cfg})[0], 400)
        self.assertNotIn(server.credential, (self.root / ident / "task.json").read_text())
        self.assertEqual(request("GET", f"/reports/{ident}")[0], 404)
        report = self.root / ident / "run/daily_eval_report.html"
        report.parent.mkdir()
        report.write_text("<h1>Fixture</h1>")
        self.assertEqual(request("GET", f"/reports/{ident}"), (200, report.read_bytes()))
        self.assertEqual(request("GET", f"/reports/{ident}/daily_eval_report.html"), (200, report.read_bytes()))
        report.with_suffix(".json").write_text('{"kind":"fixture"}')
        self.assertEqual(request("GET", f"/reports/{ident}/daily_eval_report.json"),
                         (200, report.with_suffix(".json").read_bytes()))
        self.assertEqual(request("GET", f"/reports/{ident}/execution.log")[0], 404)
        self.assertEqual(request("GET", f"/comparisons/{ident}/{'a' * 32}")[0], 404)
        self.assertEqual(request("GET", f"/comparisons/{ident}/../task.json")[0], 404)
        self.assertEqual(request("GET", "/reports/../execution.log")[0], 404)
        self.assertEqual(request("GET", f"/diffs/{ident}/{'a' * 32}")[0], 404)
        self.assertEqual(request("GET", f"/diffs/{ident}/../task.json")[0], 404)

    def test_backend_mode_ephemeral_docker_and_cache_scope_shared_execution(self):
        from contextlib import contextmanager
        from backend_container import EphemeralBackendEndpoints

        # Validation rejects invalid values and defaults legacy configs
        legacy = {k: v for k, v in self.cfg.items() if k not in ("backend_mode", "cache_scope")}
        parsed = tasks.config_from_json(legacy)
        self.assertEqual(parsed["backend_mode"], "external")
        self.assertEqual(parsed["cache_scope"], "isolated")
        with self.assertRaises(ValueError):
            tasks.config_from_json({**self.cfg, "backend_mode": "docker"})
        with self.assertRaises(ValueError):
            tasks.config_from_json({**self.cfg, "cache_scope": "global"})

        # Execute with ephemeral-docker + shared cache
        profile = deepcopy(sdk.EXAMPLE)
        profile["globals"]["rerank_enabled"] = False
        cfg = {**self.cfg, "backend_mode": "ephemeral-docker", "cache_scope": "shared",
               "access_mode": "mcp", "sdk_profile": profile}
        task = tasks.create(self.root, cfg)
        folder = self.root / task["id"]
        task.update(status="running", sut_revision="b" * 40)
        tasks.write_json(folder / "task.json", task)
        bench = self.root / "bench"
        bench.mkdir()

        ephemeral_calls = []
        stage_envs = {}

        @contextmanager
        def fake_ephemeral(run_dir, *, target_id, image=None, **_kwargs):
            ephemeral_calls.append((run_dir, target_id, image))
            yield EphemeralBackendEndpoints(
                container_name="mem2-test-ephem",
                redis_port=26379,
                es_port=29200,
                milvus_port=29530,
            )

        def fake_run(cmd, **kwargs):
            stage = "prepare" if "prepare" in cmd else "run"
            stage_envs[stage] = dict(kwargs["env"])
            if stage == "prepare":
                frozen = Path(cmd[cmd.index("prepare") + 1])
                frozen.mkdir(parents=True, exist_ok=True)
                tasks.write_json(frozen / "mini8-selection-manifest.json", {"sources": {"one": {"query_count": 1}}})
            else:
                out = Path(cmd[cmd.index("run") + 1])
                out.mkdir(parents=True, exist_ok=True)
                tasks.write_json(out / "daily_eval_report.json", {"3_question_results_and_accuracy": {
                    "overall_accuracy": {"succeeded_questions": 1, "overall_mean_score_percent": 100}}})
                (out / "daily_eval_report.html").write_text("<p>OK</p>", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0)

        from evaluation.control import console_ops
        with console_ops.use_backend_factory(fake_ephemeral), patch.object(
            tasks.subprocess, "run", side_effect=fake_run
        ):
            rc = tasks.execute(folder, ROOT, bench, self.root)

        self.assertEqual(rc, 0)
        self.assertEqual(len(ephemeral_calls), 1)
        self.assertEqual(ephemeral_calls[0][2], cfg["environment"]["backend_image"])
        self.assertEqual(stage_envs["prepare"]["MINI8_CACHE_DIR"], str(bench / "cache"))
        self.assertEqual(stage_envs["run"]["MINI8_CACHE_DIR"], str(bench / "cache"))
        self.assertEqual(stage_envs["run"]["REDIS_PORT"], "26379")
        self.assertEqual(stage_envs["run"]["ES_URL"], "http://127.0.0.1:29200")
        bindings = json.loads((folder / "sdk-profile.json").read_bytes())["bindings"]
        self.assertEqual(bindings["storage"], {
            "REDIS_URL": "redis://127.0.0.1:26379", "ES_HOSTS": "http://127.0.0.1:29200",
            "MEM2_MILVUS_URI": "http://127.0.0.1:29530",
        })
        self.assertEqual(stage_envs["run"]["MILVUS_LOW"], "http://127.0.0.1:29530")
        self.assertEqual(stage_envs["run"]["MINI8_BACKEND_MODE"], "external")
        inspected = tasks.inspect_task(folder)
        self.assertEqual(inspected["status"], "succeeded")
        self.assertTrue(inspected["ephemeral_backend_destroyed"])

    def test_http_task_diffs_daily_reports_and_daily_diffs_routes(self):
        sys.path.insert(0, str(ROOT / "tests/unit/local_mini8"))
        from test_daily_report import _sample_run_data
        from daily_report import build_daily_report, write_daily_report
        from daily_summary import build_daily_summary, write_daily_summary

        rep_a = build_daily_report(_sample_run_data(), generated_at="2026-12-01T02:00:00+08:00")
        rep_b = build_daily_report(_sample_run_data(), generated_at="2026-12-02T02:00:00+08:00")

        # 1) Create two console tasks with full canonical reports
        t1 = tasks.create(self.root, {**self.cfg, "name": "基线任务A"})
        t2 = tasks.create(self.root, {**self.cfg, "name": "实验任务B"})
        for task_obj, rep in ((t1, rep_a), (t2, rep_b)):
            folder = self.root / task_obj["id"]
            run_dir = folder / "run"
            run_dir.mkdir(parents=True)
            write_daily_report(rep, run_dir)
            task_obj.update(status="succeeded", has_report=True, completed=3, score=50.0)
            tasks.write_json(folder / "task.json", task_obj)

        # 2) Populate a scheduled daily reports directory
        daily_root = self.root / "scheduled-reports"
        d1_run = daily_root / "2026-12-01" / "agent_memory__baseline_top50"
        d2_run = daily_root / "2026-12-02" / "agent_memory__baseline_top50"
        d1_run.mkdir(parents=True)
        d2_run.mkdir(parents=True)
        write_daily_report(rep_a, d1_run)
        write_daily_report(rep_b, d2_run)
        # An archived standalone report predating the responsive table layout.
        archived_path = d1_run / "daily_eval_report.html"
        archived_html = b'<html><head><title>Archive</title></head><body><table id="q-detail-table"></table></body></html>'
        archived_path.write_bytes(archived_html)
        write_daily_summary(build_daily_summary(daily_root / "2026-12-01"), daily_root / "2026-12-01")
        # Secret file inside run dir that must NEVER be served
        (d1_run / "runtime.sqlite3").write_bytes(b"secret-db")

        server = console.ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        server.task_root = server.sut = server.bench = self.root
        server.daily_reports = daily_root
        server.revision, server.credential = "a" * 40, ""
        server.tags = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                conn.request("GET", path)
                resp = conn.getresponse()
                return resp.status, resp.getheader("Content-Security-Policy") or "", resp.read()

        # Task paired diff HTML / JSON / MD + cross-link from /comparisons
        code, csp, body = get(f"/diffs/{t1['id']}/{t2['id']}")
        self.assertEqual(code, 200)
        self.assertIn("allow-downloads", csp)
        self.assertIn("allow-popups-to-escape-sandbox", csp)
        html_diff = body.decode("utf-8")
        self.assertIn("同题配对归因 Diff 报告", html_diff)
        self.assertIn(f"/comparisons/{t1['id']}/{t2['id']}", html_diff)
        self.assertIn("href=\"/#/tasks\"", html_diff)

        code, _, body = get(f"/diffs/{t1['id']}/{t2['id']}/daily_diff.json")
        self.assertEqual(code, 200)
        self.assertIn("paired_summary", json.loads(body))

        code, _, body = get(f"/diffs/{t1['id']}/{t2['id']}/daily_diff.md")
        self.assertEqual(code, 200)
        self.assertIn("# 同题配对 Diff 报告", body.decode("utf-8"))

        code, _, body = get(f"/comparisons/{t1['id']}/{t2['id']}")
        self.assertEqual(code, 200)
        self.assertIn(f"/diffs/{t1['id']}/{t2['id']}", body.decode("utf-8"))

        # Scheduled daily reports catalog + dynamic daily-trend.html + daily-summary + single report + daily-diffs
        code, _, body = get("/api/daily-reports")
        self.assertEqual(code, 200)
        catalog = json.loads(body)
        self.assertTrue(catalog["available"])
        self.assertTrue(catalog["has_trend"])
        self.assertEqual([d["date"] for d in catalog["days"]], ["2026-12-02", "2026-12-01"])

        code, _, body = get("/daily-reports/daily-trend.html")
        self.assertEqual(code, 200)
        self.assertIn("每日评测历史趋势看板", body.decode("utf-8"))

        code, _, body = get("/daily-reports/daily-trend.json")
        self.assertEqual(code, 200)
        self.assertIn("primary_rows", json.loads(body))

        code, _, body = get("/daily-reports/2026-12-01/daily-summary.html")
        self.assertEqual(code, 200)
        self.assertIn("多对象评测横向对比汇总", body.decode("utf-8"))

        code, _, body = get("/daily-reports/2026-12-01/agent_memory__baseline_top50/daily_eval_report.html")
        self.assertEqual(code, 200)
        marker = b'<style id="daily-question-layout">'
        self.assertEqual(body.count(marker), 1)
        self.assertEqual(archived_path.read_bytes(), archived_html)
        self.assertIn(marker, (d2_run / "daily_eval_report.html").read_bytes())
        code, _, body = get("/daily-reports/2026-12-02/agent_memory__baseline_top50/daily_eval_report.html")
        self.assertEqual(code, 200)
        self.assertEqual(body.count(marker), 1)
        self.assertIn("每日评测报告", body.decode("utf-8"))

        # The console also refreshes reports exported with an earlier layout.
        old_layout = marker + b"/* old layout */</style><script>/* old script */</script>"
        older_export = archived_html.replace(b"</head>", old_layout + b"</head>")
        archived_path.write_bytes(older_export)
        code, _, body = get("/daily-reports/2026-12-01/agent_memory__baseline_top50/daily_eval_report.html")
        self.assertEqual(code, 200)
        self.assertEqual(body.count(marker), 1)
        self.assertNotIn(old_layout, body)
        self.assertEqual(archived_path.read_bytes(), older_export)

        code, _, body = get("/daily-diffs/2026-12-01/agent_memory__baseline_top50/2026-12-02/agent_memory__baseline_top50")
        self.assertEqual(code, 200)
        self.assertIn("href=\"/#/daily\"", body.decode("utf-8"))

        # Strict isolation: non-report files & traversal must 404
        self.assertEqual(get("/daily-reports/2026-12-01/agent_memory__baseline_top50/runtime.sqlite3")[0], 404)
        self.assertEqual(get("/daily-reports/../task.json")[0], 404)
        self.assertEqual(get("/daily-diffs/2026-12-01/../2026-12-02/agent_memory__baseline_top50")[0], 404)

    def test_public_origin_remote_user_max_concurrent_and_stop(self):
        # Validate --public-origin parser
        self.assertEqual(console._parse_public_origin("https://113.47.11.30/"), ("https://113.47.11.30", "113.47.11.30"))
        with self.assertRaises(ValueError):
            console._parse_public_origin("https://113.47.11.30/subpath")

        server = console.ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        server.task_root = server.sut = server.bench = self.root
        server.revision, server.credential = "a" * 40, "tok"
        server.tags = []
        server.public_origin = ("https://113.47.11.30", "113.47.11.30")
        server.max_concurrent = 1
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def req(method, path, payload=None, *, host="113.47.11.30", origin="https://113.47.11.30", user="admin"):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                headers = {"Host": host, "Content-Type": "application/json"}
                if origin is not None:
                    headers["Origin"] = origin
                if user is not None:
                    headers["X-Remote-User"] = user
                conn.request(method, path, None if payload is None else json.dumps(payload), headers)
                resp = conn.getresponse()
                return resp.status, resp.read()

        # Spoofed Host / Origin rejected
        self.assertEqual(req("GET", "/api/defaults", host="evil.example")[0], 403)
        self.assertEqual(req("POST", "/api/tasks", self.cfg, origin="https://evil.example")[0], 403)

        # Trusted public origin passes and records X-Remote-User
        code, body = req("GET", "/api/defaults")
        self.assertEqual(code, 200)
        defaults_doc = json.loads(body)
        self.assertEqual(defaults_doc["current_user"], "admin")
        self.assertEqual(defaults_doc["max_concurrent"], 1)

        code, body = req("POST", "/api/tasks", self.cfg, user="alice")
        self.assertEqual(code, 201)
        t1 = json.loads(body)
        self.assertEqual(t1["created_by"], "alice")

        code, body = req("POST", "/api/tasks", self.cfg, user="bob")
        self.assertEqual(code, 201)
        t2 = json.loads(body)
        self.assertEqual(t2["created_by"], "bob")

        # Simulate t1 holding lock as a live running task -> t2 start hits max_concurrent=1 (409)
        t1_dir = self.root / t1["id"]
        with tasks.lock_task(t1_dir):
            t1_doc = tasks.read_json(t1_dir / "task.json")
            t1_doc["status"] = "running"
            tasks.write_json(t1_dir / "task.json", t1_doc)
            self.assertEqual(tasks.active_running_count(self.root), 1)
            code, body = req("POST", f"/api/tasks/{t2['id']}/start", {"config": self.cfg})
            self.assertEqual(code, 409)
            self.assertIn("并发上限 1", json.loads(body)["error"])

        # Spawn a real sleeping child in its own session to verify POST /api/tasks/<id>/stop terminates it cleanly
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()) if sleeper.poll() is None else None)
        t1_doc = tasks.read_json(t1_dir / "task.json")
        t1_doc.update(status="running", worker_pid=sleeper.pid)
        tasks.write_json(t1_dir / "task.json", t1_doc)
        code, body = req("POST", f"/api/tasks/{t1['id']}/stop", {})
        self.assertEqual(code, 200)
        self.assertIsNotNone(sleeper.wait(timeout=5))
        self.assertEqual(json.loads(body)["status"], "interrupted")

    def test_external_port_conflict_daily_concurrency_and_explorer_fast_metadata(self):
        import fcntl
        from evaluation.control import console_explorer

        # 1) External port conflict detection while allowing ephemeral-docker
        t1 = tasks.create(self.root, {**self.cfg, "backend_mode": "external"})
        t2 = tasks.create(self.root, {**self.cfg, "backend_mode": "external"})
        t3 = tasks.create(self.root, {**self.cfg, "backend_mode": "ephemeral-docker"})
        f1 = self.root / t1["id"]
        doc1 = tasks.read_task(f1)
        doc1["status"] = "running"
        tasks.write_json(f1 / "task.json", doc1)
        lock1 = tasks.lock_task(f1)
        try:
            with self.assertRaises(tasks.Conflict) as ctx:
                tasks._check_external_port_conflicts(self.root, t2["config"], exclude_id=t2["id"])
            self.assertIn("外部存储端口冲突", str(ctx.exception))
            tasks._check_external_port_conflicts(self.root, t3["config"], exclude_id=t3["id"])
            self.assertEqual(tasks.active_running_count(self.root, exclude_id=t2["id"]), 1)
        finally:
            lock1.close()

        # 2) Active daily routine lock counts toward active_running_count
        reports_root = self.root / "reports"
        reports_root.mkdir()
        daily_lock_file = (reports_root / ".console-daily-active.lock").open("a+")
        fcntl.flock(daily_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.assertEqual(
                tasks.active_running_count(self.root, exclude_id=t2["id"], reports_root=reports_root),
                1,
            )
        finally:
            fcntl.flock(daily_lock_file, fcntl.LOCK_UN)
            daily_lock_file.close()

        # 3) console_explorer fast head/tail metadata extraction works on >128KB history-build JSON
        big_json = self.root / "history-build-big.json"
        big_payload = (
            '{"history_id":"hist_fast_001","sample_id":42,'
            '"persisted_units":["' + ("x" * 160_000) + '"],'
            '"allocation":null}\n'
        )
        big_json.write_text(big_payload, encoding="utf-8")
        hid, sid, alloc = console_explorer._fast_extract_store_metadata(big_json)
        self.assertEqual(hid, "hist_fast_001")
        self.assertEqual(sid, 42)
        self.assertIsNone(alloc)
        # Dead local port returns False from _tcp_listening
        self.assertFalse(console_explorer._tcp_listening("http://127.0.0.1:1"))

        # 4) console_explorer log_page trims incomplete trailing UTF-8 sequence for running task & isolates corrupted builds
        log_task = tasks.create(self.root, self.cfg)
        log_dir = self.root / log_task["id"]
        doc_run = tasks.read_task(log_dir)
        doc_run["status"] = "running"
        tasks.write_json(log_dir / "task.json", doc_run)
        # Write valid Chinese + 2 leading bytes of a 3-byte UTF-8 char (incomplete)
        (log_dir / "execution.log").write_bytes("日志开始".encode("utf-8") + b"\xe4\xb8")
        page = console_explorer.log_page(log_dir, {})
        self.assertTrue(page["task_active"])
        self.assertEqual(page["text"], "日志开始")
        self.assertEqual(page["end"], len("日志开始".encode("utf-8")))
        # Corrupted history-build JSON in REAL _build_dir is ignored while valid store works for list/get/backends
        hdir = console_explorer._build_dir(log_dir)
        hdir.mkdir(parents=True)
        (hdir / ("a" * 64 + ".json")).write_text("{corrupt", encoding="utf-8")
        tasks.write_json(log_dir / "run" / "mini8-run.json", {"run_id": "run_real_01"})
        valid_id = "b" * 64
        valid_scope = {"org": "o1", "space": "s1", "user": "u1", "agent": "a1", "session": "sess1"}
        tasks.write_json(hdir / f"{valid_id}.json", {
            "history_id": "hist_real_01",
            "sample_id": 7,
            "allocation": {
                "schema_version": 1,
                "memory_store_id": "c" * 64,
                "run_id": "run_real_01",
                "sample_id": 7,
                "sample_attempt": 1,
                "purpose": "daily_eval_history",
                "method_fingerprint": "d" * 64,
                "created_at": "2026-12-05T00:00:00+00:00",
                "scope": valid_scope,
                "redis": {"url_identity": "redis://127.0.0.1:1/0", "database": 0, "scope_prefix": "o1:s1:u1:a1:sess1:"},
                "elasticsearch": {"endpoint_identity": "http://127.0.0.1:1", "indexes": ["idx_0", "idx_1", "idx_2"]},
                "milvus": {"uri_identity": "http://127.0.0.1:1", "collections": ["col_0", "col_1", "col_2"]},
            },
            "persisted_units": [{"id": "unit_01", "scope": valid_scope, "tier": "core", "lifecycle": "active"}],
        })
        catalog = console_explorer.store_catalog(log_dir)
        self.assertEqual([s["id"] for s in catalog], [valid_id])
        listed = console_explorer.task_read(log_dir, valid_id, "list", {"scope": valid_scope})
        self.assertEqual(listed["count"], 1)
        got = console_explorer.task_read(log_dir, valid_id, "get", {"scope": valid_scope, "unit_id": "unit_01"})
        self.assertEqual(got["id"], "unit_01")
        # External task with offline ports must NOT claim ephemeral_recycled=True
        ext_backends = console_explorer.task_read(log_dir, valid_id, "backends", {})
        self.assertFalse(ext_backends.get("ephemeral_recycled", False))
        self.assertIn("elasticsearch", ext_backends.get("backends_offline", []))
        # Ephemeral-docker task with offline ports MUST set ephemeral_recycled=True
        doc_run["config"]["backend_mode"] = "ephemeral-docker"
        tasks.write_json(log_dir / "task.json", doc_run)
        ephem_backends = console_explorer.task_read(log_dir, valid_id, "backends", {})
        self.assertTrue(ephem_backends.get("ephemeral_recycled"))

        # 5) SDK routine target records sdk_profile_file matching the suffixed filename & ephemeral env marker
        from backend_container import EphemeralBackendEndpoints
        ep_env = EphemeralBackendEndpoints("c", 16483, 19200, 19539).env_overrides()
        self.assertEqual(ep_env["MINI8_EPHEMERAL_BACKEND"], "1")
        profile = deepcopy(sdk.EXAMPLE)
        profile["globals"]["rerank_enabled"] = False
        sdk_cfg = {**self.cfg, "sdk_profile": profile}
        sdk_dir = self.root / "sdk-routine-out"
        sdk_dir.mkdir()
        target = tasks.build_target_entry(
            sdk_dir, ROOT, sdk_cfg,
            target_id="agent_memory__sdk_custom",
            config_group="sdk_custom",
            artifact_suffix="0_sdk_custom",
        )
        self.assertEqual(target["system_params"]["sdk_profile_file"], "sdk-profile-0_sdk_custom.json")
        self.assertTrue((sdk_dir / "sdk-profile-0_sdk_custom.json").is_file())

    def test_checkout_revision_caches_and_invalidates_on_new_commit(self):
        repo = self.root / "git-repo"
        repo.mkdir()
        git_env = {
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com",
        }
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "a.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True, env=git_env)

        envs._checkout_revision_cached.cache_clear()
        with patch("evaluation.control.console_environment.subprocess.run", wraps=subprocess.run) as run_spy:
            rev1 = envs.checkout_revision(repo)
            rev2 = envs.checkout_revision(repo)
            self.assertEqual(rev1, rev2)
            self.assertEqual(len(rev1), 40)
            self.assertEqual(run_spy.call_count, 1)

        (repo / "a.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c2"], check=True, env=git_env)
        rev3 = envs.checkout_revision(repo)
        self.assertNotEqual(rev3, rev1)
        self.assertEqual(len(rev3), 40)

    def test_http_gzip_compression_for_large_json(self):
        import gzip

        bench = self.root / "gz-bench"
        (bench / "cache").mkdir(parents=True)
        with console.ThreadingHTTPServer(("127.0.0.1", 0), console.Handler) as server:
            server.task_root = self.root
            server.bench = bench
            server.sut = self.root
            server.revision = "deadbeef"
            server.tags = []
            server.credential = ""
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            host = f"127.0.0.1:{server.server_port}"
            with closing(http.client.HTTPConnection(host, timeout=5)) as conn:
                conn.request("GET", "/api/defaults", headers={"Host": host, "Accept-Encoding": "gzip, deflate"})
                resp = conn.getresponse()
                raw = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
                self.assertIn("Accept-Encoding", resp.getheader("Vary") or "")
                parsed = json.loads(gzip.decompress(raw).decode("utf-8"))
                self.assertEqual(parsed["revision"], "deadbeef")

            # Also verify daily-trend.html returns ETag + 304 Not Modified
            reports_dir = bench / "reports"
            reports_dir.mkdir(parents=True)
            trend_file = reports_dir / "daily-trend.html"
            trend_file.write_text("<html><head></head><body>trend</body></html>", encoding="utf-8")
            with closing(http.client.HTTPConnection(host, timeout=5)) as conn:
                conn.request("GET", "/daily-reports/daily-trend.html?embed=1", headers={"Host": host})
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 200)
                etag = r1.getheader("ETag")
                self.assertTrue(etag)
                self.assertIn("max-age=", r1.getheader("Cache-Control") or "")
            with closing(http.client.HTTPConnection(host, timeout=5)) as conn:
                conn.request(
                    "GET",
                    "/daily-reports/daily-trend.html?embed=1",
                    headers={"Host": host, "If-None-Match": etag},
                )
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 304)

    def test_explorer_compact_history_build_uses_fast_metadata_and_query_index(self):
        from evaluation.control import console_explorer

        task_dir = self.root / ("a" * 32)
        bdir = task_dir / "run/artifacts/canonical/history-builds"
        idir = task_dir / "run/artifacts/canonical/history-query-indexes"
        bdir.mkdir(parents=True)
        idir.mkdir(parents=True)
        hid = "b" * 64
        scope = {"org": "o1", "space": "s1", "user": "u1", "agent": "a1", "session": "sess1"}
        units = [{"id": f"u{i}", "scope": scope, "content": "x" * 1000} for i in range(90)]
        build_doc = {
            "schema_version": 2,
            "history_id": "compact_hist_01",
            "source_id": "longmemeval",
            "sample_id": 42,
            "persisted_units": units,
            "allocation": {
                "schema_version": 1,
                "memory_store_id": "c" * 64,
                "run_id": "run_compact_01",
                "sample_id": 42,
                "sample_attempt": 1,
                "purpose": "daily_eval_history",
                "method_fingerprint": "d" * 64,
                "created_at": "2026-12-07T00:00:00+00:00",
                "scope": scope,
                "redis": {"url_identity": "redis://127.0.0.1:1/0", "database": 0, "scope_prefix": "o1:s1:u1:a1:sess1:"},
                "elasticsearch": {"endpoint_identity": "http://127.0.0.1:1", "indexes": ["i0", "i1", "i2"]},
                "milvus": {"uri_identity": "http://127.0.0.1:1", "collections": ["c0", "c1", "c2"]},
            },
            "manifest_sha256": "e" * 64,
            "query_ids": ["q1"],
        }
        build_path = bdir / f"{hid}.json"
        build_path.write_text(json.dumps(build_doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        self.assertGreater(build_path.stat().st_size, 65536)

        index_doc = {
            "schema_version": 1,
            "history_id": "compact_hist_01",
            "key_sessions": {},
            "provenance_index": {},
            "units_by_id": {
                f"u{i}": {"unit_id": f"u{i}", "content": "x", "timestamp": "", "speaker": "", "session_id": "", "turn_id": ""}
                for i in range(90)
            },
        }
        index_path = idir / f"{hid}.json"
        index_path.write_text(json.dumps(index_doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tasks.write_json(task_dir / "run/mini8-run.json", {"run_id": "run_compact_01"})
        tasks.write_json(
            task_dir / "run/daily_eval_report.json",
            {
                "3_question_results_and_accuracy": {
                    "questions": [
                        {
                            "index": 1,
                            "is_primary_cutoff": True,
                            "query_id": "q1",
                            "history_id": "compact_hist_01",
                            "source_id": "longmemeval",
                            "question": "test?",
                            "score": 1.0,
                            "retrieved_contexts": [
                                {"rank": 1, "unit_id": "u0", "content": "x"},
                                {"rank": 2, "unit_id": "missing_u", "content": "y"},
                            ],
                        }
                    ]
                }
            },
        )

        console_explorer._store_metadata.cache_clear()
        console_explorer._cached_store_unit_stats.cache_clear()
        console_explorer._store_catalog_cached.cache_clear()
        console_explorer._cached_query_index_unit_ids.cache_clear()
        real_read_json = tasks.read_json

        def guarded_read_json(p):
            if Path(p) == build_path:
                raise AssertionError("must not full-parse compact history-build")
            return real_read_json(p)

        with patch.object(tasks, "read_json", side_effect=guarded_read_json):
            catalog = console_explorer.store_catalog(task_dir)
            q_resp = console_explorer.task_read(task_dir, hid, "questions", {"scope": scope})
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0]["name"], "compact_hist_01")
        self.assertEqual(catalog[0]["dataset"], "longmemeval")
        self.assertEqual(catalog[0]["unit_count"], 90)
        self.assertEqual(q_resp["snapshot_unit_count"], 90)
        self.assertEqual(len(q_resp["items"]), 1)
        ctxs = q_resp["items"][0]["retrieved_contexts"]
        self.assertTrue(ctxs[0]["exists_in_snapshot"])
        self.assertFalse(ctxs[1]["exists_in_snapshot"])

    def test_console_http_server_backlog_and_concurrent_static_burst(self):
        from concurrent.futures import ThreadPoolExecutor

        self.assertGreaterEqual(console.ConsoleHTTPServer.request_queue_size, 128)
        self.assertTrue(console.ConsoleHTTPServer.daemon_threads)
        self.assertTrue(console.Handler.disable_nagle_algorithm)

        bench = self.root / "burst-bench"
        (bench / "cache").mkdir(parents=True)
        with console.ConsoleHTTPServer(("127.0.0.1", 0), console.Handler) as server:
            server.task_root = self.root
            server.bench = bench
            server.sut = self.root
            server.revision = "deadbeef"
            server.tags = []
            server.credential = ""
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            host = f"127.0.0.1:{server.server_port}"
            paths = list(console.STATIC.keys()) * 2

            def fetch_one(p):
                with closing(http.client.HTTPConnection(host, timeout=5)) as conn:
                    conn.request("GET", p, headers={"Host": host, "Accept-Encoding": "gzip"})
                    resp = conn.getresponse()
                    resp.read()
                    return resp.status

            with ThreadPoolExecutor(max_workers=len(paths)) as pool:
                statuses = list(pool.map(fetch_one, paths))
            self.assertTrue(all(code == 200 for code in statuses), statuses)
