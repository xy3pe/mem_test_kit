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
from evaluation.control import daily_console as tasks
from evaluation.control import console_environment as envs
from evaluation.control import memory_overrides as memory
from evaluation.control import console_sdk_profile as sdk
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
            for llm in (True, False):
                for embedding in (True, False):
                    cfg = {**spec["config"], "cache": {"llm": llm, "embedding": embedding}}
                    task = tasks.create(self.root, cfg)
                    suite = tasks.write_suite(self.root / task["id"], ROOT, task["config"])
                    policy = next(t.cache for t in load_suite_config(suite, env={}).targets if t.id == "console")
                    self.assertEqual(policy.llm_cache_mode, "read-write" if llm else "bypass")
                    self.assertEqual(policy.embedding_cache_mode, "read-write" if embedding else "bypass")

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
