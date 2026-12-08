"""Integration tests for Phase 64 Console Profile APIs, 4-dimension launch, and suite_config metadata."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "local-mini8"))
sys.path.insert(0, str(ROOT / "template"))

import console
import daily_runner
import suite_config
from evaluation.control import console_profiles as profiles
from evaluation.control import daily_console


class ConsoleProfileHttpAndSuiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "tasks"
        self.bench = Path(self.tmp.name) / "bench"
        self.reports = Path(self.tmp.name) / "reports"
        self.sut = Path(self.tmp.name) / "sut"
        self.root.mkdir(parents=True)
        (self.bench / "cache").mkdir(parents=True)
        (self.bench / "env/venv/bin").mkdir(parents=True)
        (self.sut / "jiuwen_memory/api").mkdir(parents=True)
        self.reports.mkdir(parents=True)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        self.server.task_root = self.root
        self.server.bench = self.bench
        self.server.sut = self.sut
        self.server.daily_reports = self.reports
        self.server.revision = "a" * 40
        self.server.tags = []
        self.server.credential = "test-cred"
        self.server.public_origin = None
        self.server.max_concurrent = 2
        self.server.explorer_mcp = ""
        self.server.allow_local_sut = True
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Origin": self.base}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_profile_crud_diff_and_launch_dispatch(self):
        # 1. Model profiles seeded & CRUD
        code, mp_list = self._req("GET", "/api/model-profiles")
        self.assertEqual(code, 200)
        self.assertEqual(len(mp_list["profiles"]), 1)
        default_mp = mp_list["profiles"][0]

        new_mp = {
            "id": "qwen_judge",
            "name": "Qwen Judge Preset",
            "roles": {
                **default_mp["roles"],
                "judge_llm": {**default_mp["roles"]["judge_llm"], "model": "Qwen3-Judge"},
            },
        }
        code, saved_mp = self._req("POST", "/api/model-profiles", new_mp)
        self.assertEqual(code, 201)
        self.assertNotEqual(saved_mp["judge_model_fingerprint"], default_mp["judge_model_fingerprint"])

        # Reject plaintext key over HTTP
        bad_mp = {
            "name": "bad",
            "roles": {
                **default_mp["roles"],
                "construction_llm": {**default_mp["roles"]["construction_llm"], "api_key_env": "sk-plaintext"},
            },
        }
        code, err = self._req("POST", "/api/model-profiles", bad_mp)
        self.assertEqual(code, 400)
        self.assertIn("明文 API Key", err["error"])

        # 2. System profiles seeded from daily_suite.yml & CRUD + Diff
        code, sp_list = self._req("GET", "/api/system-profiles")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(sp_list["profiles"]), 2)
        first_id = sp_list["profiles"][0]["id"]
        second_id = sp_list["profiles"][1]["id"]

        code, diff_doc = self._req("GET", f"/api/system-profiles/diff?a={first_id}&b={second_id}")
        self.assertEqual(code, 200)
        self.assertIn("changes", diff_doc)
        self.assertFalse(diff_doc["same"])

        # 3. Single-profile /api/launch delegates to daily_console.launch_from_profile
        with mock.patch.object(daily_console, "launch_from_profile", return_value={"id": "a" * 32, "status": "running"}) as m_single:
            code, res = self._req("POST", "/api/launch", {
                "profile_ids": [first_id],
                "model_profile_id": "qwen_judge",
                "sample": "mini",
                "runtime": {"workers": 2, "cache_scope": "shared_ro", "backend_mode": "ephemeral-docker"},
            })
        self.assertEqual(code, 201)
        self.assertEqual(res["mode"], "single")
        self.assertEqual(m_single.call_count, 1)
        preferred_plan = {**sp_list["profiles"][0], "preferred_model_profile_id": "qwen_judge"}
        code, _ = self._req("POST", f"/api/system-profiles/{first_id}", preferred_plan)
        self.assertEqual(code, 200)
        with mock.patch.object(daily_console, "launch_from_profile", return_value={"id": "a" * 32}) as launch:
            for extra, expected in (({}, "qwen_judge"), ({"model_profile_id": "default"}, "default")):
                code, _ = self._req("POST", "/api/launch", {"profile_ids": [first_id], "sample": "mini", **extra})
                self.assertEqual(code, 201)
                self.assertEqual(launch.call_args.kwargs["model_profile"]["id"], expected)

        # 4. Multi-profile /api/launch delegates to daily_trigger.launch_profile_suite
        with mock.patch.object(console.daily_trigger, "launch_profile_suite", return_value={"batch_id": "2026-12-05_15-00-00", "targets": [first_id, second_id]}) as m_suite:
            code, res = self._req("POST", "/api/launch", {
                "profile_ids": [first_id, second_id],
                "model_profile_id": "qwen_judge",
                "sample": "mini",
            })
        self.assertEqual(code, 202)
        self.assertEqual(res["mode"], "suite")
        self.assertEqual(m_suite.call_count, 1)

    def test_plan_save_requires_an_existing_llm_preset(self):
        _, data = self._req("GET", "/api/system-profiles")
        for subject in ("agent_memory", "resurface", "mnemotree"):
            with self.subTest(subject=subject):
                original = next(p for p in data["profiles"] if p["subject_id"] == subject)
                plan = {**original, "id": f"new_{subject}", "daily_routine": False}
                plan.pop("preferred_model_profile_id", None)
                path = "/api/system-profiles"
                code, error = self._req("POST", path, plan)
                self.assertEqual(code, 400)
                self.assertIn("LLM", error["error"])
                code, saved = self._req("POST", path, {**plan, "preferred_model_profile_id": "default"})
                self.assertEqual(code, 201, saved)
                item = f"{path}/{saved['id']}"
                for invalid, status in (("", 400), ("missing-preset", 404)):
                    code, error = self._req("POST", item, {**saved, "preferred_model_profile_id": invalid})
                    self.assertEqual(code, status)
                    self.assertIn("LLM", error["error"])
                    self.assertEqual(self._req("GET", item)[1]["updated"], saved["updated"])

    def test_launch_uses_each_plans_model_and_sweep_inherits_it(self):
        _, models = self._req("GET", "/api/model-profiles")
        default = models["profiles"][0]
        roles = dict(default["roles"])
        roles["construction_llm"] = {**roles["construction_llm"], "model": "Plan-LLM", "api_key_env": "PLAN_LLM_KEY"}
        roles["judge_llm"] = {**roles["judge_llm"], "model": "Plan-Judge", "api_key_env": "PLAN_JUDGE_KEY"}
        code, bound = self._req("POST", "/api/model-profiles", {"id": "plan_model", "name": "Plan model", "roles": roles})
        self.assertEqual(code, 201, bound)
        _, plans = self._req("GET", "/api/system-profiles")
        base = next(p for p in plans["profiles"] if p["subject_id"] == "agent_memory")
        code, plan = self._req("POST", "/api/system-profiles", {
            **base, "id": "bound_plan", "name": "Bound plan", "daily_routine": False,
            "routine_target_id": "", "routine_config_group": "", "preferred_model_profile_id": bound["id"],
        })
        self.assertEqual(code, 201, plan)
        with (
            mock.patch.dict(os.environ, {"PLAN_JUDGE_KEY": "bound-judge", "PLAN_LLM_KEY": "bound-llm",
                                         "CONSOLE_DEFAULT_API_KEY": "default-credential"}),
            mock.patch.object(console.daily_trigger, "start_daily_run", return_value={"batch_id": "test"}) as start,
        ):
            for ids, options, expected in (
                ([plan["id"], base["id"]], {}, [bound, default]),
                ([plan["id"]], {"sweep": {"param_key": "cutoff", "values": [10, 20]}}, [bound, bound]),
            ):
                with self.subTest(ids=ids):
                    code, result = self._req("POST", "/api/launch", {"profile_ids": ids, "sample": "mini", **options})
                    self.assertEqual(code, 202, result)
                    launch = start.call_args.kwargs
                    suite_file = console.daily_trigger._materialize_routine_suite(
                        self.reports / ("sweep" if options else "compare"), ROOT, launch["custom_targets"],
                    )
                    suite = suite_config.load_suite_config(suite_file)
                    self.assertEqual([t.profile_metadata["model_profile_id"] for t in suite.targets], [m["id"] for m in expected])
                    self.assertEqual([t.llm.model for t in suite.targets], [m["roles"]["construction_llm"]["model"] for m in expected])
                    self.assertEqual([t.judge_llm.model for t in suite.targets], [m["roles"]["judge_llm"]["model"] for m in expected])
                    self.assertNotIn("bound-judge", suite_file.read_text())
                    if not options:
                        seen = {}

                        def capture_prepare(cmd, cwd, env):
                            seen[cmd[cmd.index("--target") + 1]] = (
                                env["API_KEY"], env["JUDGE_API_KEY"], env.get("MINI8_TARGET_MODEL_KEYS"),
                            )
                            return 1  # Stop before any evaluation or model access.

                        with mock.patch.dict(os.environ, {**launch["extra_env"], "MINI8_BACKEND_MODE": "external"}):
                            daily_runner.run_daily_suite(suite, run_date="2026-12-08", reports_root=self.reports, executor=capture_prepare)
                        self.assertEqual(seen, {
                            suite.targets[0].id: ("bound-llm", "bound-judge", None),
                            suite.targets[1].id: ("default-credential", "default-credential", None),
                        })

    def test_build_target_entry_and_suite_config_roundtrip_model_roles_and_metadata(self):
        sp = profiles.validate_system_profile({
            "id": "sp_demo",
            "name": "Demo Profile",
            "subject_id": "agent_memory",
            "cutoff": 20,
            "method": {"engine": "in_memory", "access_mode": "sdk", "infer": True, "classifier": "llm", "rewrite": False, "overrides": {}},
        })
        mp = profiles.list_model_profiles(self.root, kit=ROOT)[0]
        mp["roles"]["judge_llm"]["model"] = "Judge-Special-V1"
        mp["roles"]["qa_llm"]["model"] = "QA-Special-V1"
        with mock.patch.dict(os.environ, {"MINI8_WORKERS": ""}, clear=False):
            cfg = profiles.compile_profile_to_console_config(sp, mp, sample="mini", bench=self.bench)
            self.assertEqual(cfg["workers"], 32)
            self.assertEqual(daily_console.defaults(self.bench)["default_workers"], 32)
        with mock.patch.dict(os.environ, {"MINI8_WORKERS": "20"}, clear=False):
            cfg_env = profiles.compile_profile_to_console_config(sp, mp, sample="mini", bench=self.bench)
            self.assertEqual(cfg_env["workers"], 20)
            self.assertEqual(daily_console.defaults(self.bench)["default_workers"], 20)
        self.assertEqual(cfg["backend_mode"], "ephemeral-docker")
        self.assertEqual(cfg["cache_scope"], "shared_ro")
        meta = profiles.profile_metadata_for_target(sp, mp)

        suite_path = daily_console.write_suite(self.root, ROOT, cfg, model_profile=mp, profile_metadata=meta)
        loaded = suite_config.load_suite_config(suite_path)
        t = loaded.targets[0]
        self.assertIsNotNone(t.judge_llm)
        self.assertEqual(t.judge_llm.model, "Judge-Special-V1")
        self.assertIsNotNone(t.qa_llm)
        self.assertEqual(t.qa_llm.model, "QA-Special-V1")
        self.assertEqual(t.profile_metadata["system_profile_id"], "sp_demo")
        self.assertEqual(t.profile_metadata["config_fingerprint"], sp["config_fingerprint"])

        run_spec = t.to_run_spec(run_date="2026-12-05")
        self.assertEqual(run_spec["config_group"]["judge_llm"]["model"], "Judge-Special-V1")
        self.assertEqual(run_spec["config_group"]["profile_metadata"]["system_profile_id"], "sp_demo")

    def test_canonical_profile_http_endpoints_and_roundtrip(self):
        code, cat = self._req("GET", "/api/canonical-profile/catalog")
        self.assertEqual(code, 200)
        self.assertEqual(cat["schema_version"], 2)
        self.assertGreaterEqual(len(cat["feature_packs"]), 8)

        code, resolved = self._req("POST", "/api/canonical-profile/resolve", {
            "base_preset": "baseline_top50",
            "feature_packs": ["write_infer", "hybrid_recall", "layered_index"],
            "overrides": {"fuser.default.params.fusion_rrf_k": 33},
        })
        self.assertEqual(code, 200)
        self.assertIn("globals.layers_index_enabled", resolved["diff_vs_base"])

        code, from_yaml = self._req("POST", "/api/canonical-profile/from-yaml", {
            "yaml": resolved["full_yaml"],
            "base_preset": "baseline_top50",
        })
        self.assertEqual(code, 200)
        self.assertEqual(from_yaml["config_fingerprint"], resolved["config_fingerprint"])

        # Reject forbidden transport key via /api/canonical-profile/resolve
        code, err = self._req("POST", "/api/canonical-profile/resolve", {
            "base_preset": "baseline_top50",
            "overrides": {"globals.llm_api_key": "sk-bad"},
        })
        self.assertEqual(code, 400)
        self.assertIn("禁止", err["error"])

    def test_system_profile_daily_routine_drives_trigger_defaults(self):
        # Creating a daily_routine=True SystemProfile immediately surfaces in /api/daily/trigger-defaults
        code, created = self._req("POST", "/api/system-profiles", {
            "id": "custom_layered_routine",
            "preferred_model_profile_id": "default",
            "name": "Agent Memory · 分层例行",
            "subject_id": "agent_memory",
            "cutoff": 50,
            "daily_routine": True,
            "routine_config_group": "layered_routine",
            "routine_target_id": "agent_memory__layered_routine",
            "method": {
                "base_preset": "l0_l1_layered",
                "feature_packs": ["write_infer", "hybrid_recall", "layered_index"],
                "overrides": {},
            },
        })
        self.assertEqual(code, 201)
        code, td = self._req("GET", "/api/daily/trigger-defaults")
        self.assertEqual(code, 200)
        tids = [t["id"] for t in td["available_targets"]]
        self.assertIn("agent_memory__layered_routine", tids)

        # Toggling daily_routine=False removes it from /api/daily/trigger-defaults
        code, updated = self._req("POST", f"/api/system-profiles/{created['id']}", {
            **created,
            "daily_routine": False,
        })
        self.assertEqual(code, 200)
        code, td2 = self._req("GET", "/api/daily/trigger-defaults")
        self.assertNotIn("agent_memory__layered_routine", [t["id"] for t in td2["available_targets"]])

    def test_launch_profile_suite_resolves_bench_local_env_embed_key_without_no_auth_clobber(self):
        import os
        from evaluation.control import daily_trigger

        (self.bench / "mem_test_kit/local-mini8").mkdir(parents=True, exist_ok=True)
        (self.bench / "mem_test_kit/local-mini8/local.env").write_text(
            'export EMBED_MODEL_NAME="BAAI/bge-m3"\n'
            'export EMBED_BASE_URL="https://api.siliconflow.cn/v1"\n'
            'export EMBED_API_KEY="sk-bench-embed-secret"\n',
            encoding="utf-8",
        )
        sp1 = profiles.validate_system_profile({
            "id": "sp_a",
            "name": "A",
            "subject_id": "agent_memory",
            "cutoff": 50,
            "method": {"engine": "in_memory", "access_mode": "sdk", "infer": True, "classifier": "llm", "rewrite": False, "overrides": {}},
        })
        sp2 = profiles.validate_system_profile({
            "id": "sp_b",
            "name": "B",
            "subject_id": "agent_memory",
            "cutoff": 50,
            "method": {"engine": "in_memory", "access_mode": "sdk", "infer": False, "classifier": "keyword", "rewrite": False, "overrides": {}},
        })
        with mock.patch.dict(os.environ, {"CONSOLE_DEFAULT_API_KEY": "sk-llm"}, clear=True):
            mp = profiles.list_model_profiles(self.root, kit=ROOT, bench=self.bench)[0]
            self.assertEqual(mp["roles"]["embedding"]["base_url"], "https://api.siliconflow.cn/v1")
            self.assertEqual(mp["roles"]["embedding"]["api_key_env"], "EMBED_API_KEY")
            with mock.patch.object(daily_trigger, "start_daily_run", return_value={"batch_id": "2026-12-07_09-00-00"}) as m_start:
                daily_trigger.launch_profile_suite(
                    self.reports,
                    self.bench,
                    ROOT,
                    self.sut,
                    system_profiles=[sp1, sp2],
                    model_profile=mp,
                    sample="mini",
                    task_root=self.root,
                    credential="sk-llm",
                    allow_local=True,
                )
            extra = m_start.call_args.kwargs["extra_env"]
            self.assertEqual(extra.get("EMBED_API_KEY"), "sk-bench-embed-secret")
            self.assertNotIn("MINI8_RERANK_KEY", extra)

            # Even if embedding.api_key_env is empty, launch_profile_suite must NOT inject "no-auth"
            mp_no_key = {**mp, "roles": {**mp["roles"], "embedding": {**mp["roles"]["embedding"], "api_key_env": ""}}}
            with mock.patch.object(daily_trigger, "start_daily_run", return_value={"batch_id": "2026-12-07_09-00-01"}) as m_start2:
                daily_trigger.launch_profile_suite(
                    self.reports,
                    self.bench,
                    ROOT,
                    self.sut,
                    system_profiles=[sp1, sp2],
                    model_profile=mp_no_key,
                    sample="mini",
                    task_root=self.root,
                    credential="sk-llm",
                    allow_local=True,
                )
            extra2 = m_start2.call_args.kwargs["extra_env"]
            self.assertNotIn("EMBED_API_KEY", extra2)

    def test_static_assets_and_catalog_support_etag_304_revalidation(self):
        for path in ("/profile-editor.js", "/api/canonical-profile/catalog", "/api/defaults"):
            with self.subTest(path=path):
                req1 = Request(self.base + path, headers={"Origin": self.base})
                with urlopen(req1, timeout=10) as r1:
                    self.assertEqual(r1.status, 200)
                    etag = r1.headers.get("ETag")
                    cc = r1.headers.get("Cache-Control", "")
                    body = r1.read()
                self.assertTrue(etag)
                self.assertIn("no-cache", cc)
                self.assertGreater(len(body), 100)

                req2 = Request(self.base + path, headers={"Origin": self.base, "If-None-Match": etag})
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req2, timeout=10)
                self.assertEqual(ctx.exception.code, 304)
                self.assertEqual(ctx.exception.headers.get("ETag"), etag)
                self.assertEqual(ctx.exception.read(), b"")

    def test_active_profile_suite_preserves_trigger_source_and_omits_finished_at(self):
        from evaluation.control import daily_trigger

        batch_id = "2026-12-07_10-01-49"
        tdir = self.reports / batch_id / "agent_memory__baseline_top50"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "run-status.json").write_text(
            json.dumps({
                "started_at": "2026-12-07T10:02:59+08:00",
                "updated_at": "2026-12-07T10:03:00+08:00",
                "state": "running",
            }),
            encoding="utf-8",
        )
        batch = daily_trigger._batch_sort_and_aggregate(
            batch_id,
            self.reports / batch_id,
            is_active=True,
            active_status={
                "active": True,
                "can_stop": True,
                "phase": "running",
                "is_official_main": False,
                "sampling_preset": "daily_422",
                "triggered_by": "admin",
                "trigger_source": "profile_suite",
                "started_at": "2026-12-07T10:01:49+08:00",
                "elapsed_seconds": 600,
                "sut_source": {"repo_url": "", "repo_label": "openJiuwen/agent-memory", "ref": "mem2.0"},
                "planned_targets": ["agent_memory__baseline_top50"],
            },
            suite_targets_by_id={},
            linked_map={},
        )
        self.assertEqual(batch["trigger_source"], "profile_suite")
        self.assertEqual(batch["kind"], "custom_suite")
        self.assertEqual(batch["targets"][0]["status"], "running")
        self.assertEqual(batch["targets"][0]["finished_at"], "")

    def test_delete_standalone_task_and_daily_batch_guards(self):
        import fcntl

        # 1. Standalone failed/completed task can be deleted; shared cache untouched
        sentinel = self.bench / "cache" / "keep.txt"
        sentinel.write_text("ok", encoding="utf-8")
        created = daily_console.create(self.root, dict(daily_console.DEFAULT), self.bench)
        tid = created["id"]
        tfolder = self.root / tid
        tdoc = json.loads((tfolder / "task.json").read_text(encoding="utf-8"))
        tdoc["status"] = "failed"
        (tfolder / "task.json").write_text(json.dumps(tdoc), encoding="utf-8")

        # Locked/running task is refused (409)
        tdoc["status"] = "running"
        (tfolder / "task.json").write_text(json.dumps(tdoc), encoding="utf-8")
        with (tfolder / ".lock").open("a", encoding="utf-8") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, err = self._req("POST", f"/api/tasks/{tid}/delete", {})
            self.assertEqual(code, 409)
            self.assertIn("禁止删除", err["error"])
            fcntl.flock(lk, fcntl.LOCK_UN)

        tdoc["status"] = "failed"
        (tfolder / "task.json").write_text(json.dumps(tdoc), encoding="utf-8")
        code, res = self._req("POST", f"/api/tasks/{tid}/delete", {})
        self.assertEqual(code, 200)
        self.assertTrue(res["deleted"])
        self.assertFalse(tfolder.exists())
        self.assertTrue(sentinel.is_file())

        # 2. Failed 0/422 formal batch can be deleted & cleans linked shell task + stale daily-trend
        fail_bid = "2026-12-07_00-00-05"
        fail_dir = self.reports / fail_bid / "agent_memory__baseline_top50"
        fail_dir.mkdir(parents=True, exist_ok=True)
        (fail_dir / "run-status.json").write_text(json.dumps({"state": "failed"}), encoding="utf-8")
        (self.reports / "daily-trend.html").write_text("<html>stale</html>", encoding="utf-8")

        linked_id = "b" * 32
        linked_dir = self.root / linked_id
        linked_dir.mkdir(parents=True, exist_ok=True)
        (linked_dir / "task.json").write_text(
            json.dumps({
                "id": linked_id,
                "config": dict(daily_console.DEFAULT),
                "status": "interrupted",
                "daily_batch_id": fail_bid,
            }),
            encoding="utf-8",
        )
        # Linked shell task cannot be deleted directly via /api/tasks/<id>/delete
        code, err = self._req("POST", f"/api/tasks/{linked_id}/delete", {})
        self.assertEqual(code, 409)
        self.assertIn("批次", err["error"])

        # Deleting the failed batch removes both batch dir, linked task, and stale daily-trend.html
        code, del_res = self._req("POST", f"/api/daily/runs/{fail_bid}/delete", {})
        self.assertEqual(code, 200)
        self.assertTrue(del_res["deleted"])
        self.assertIn(linked_id, del_res["removed_tasks"])
        self.assertFalse((self.reports / fail_bid).exists())
        self.assertFalse(linked_dir.exists())
        self.assertFalse((self.reports / "daily-trend.html").exists())
        self.assertTrue(sentinel.is_file())

        # 3. Succeeded formal daily batch is protected (409) unless explicitly confirmed
        ok_bid = "2026-12-05_00-00-13"
        ok_dir = self.reports / ok_bid / "agent_memory__baseline_top50"
        ok_dir.mkdir(parents=True, exist_ok=True)
        (ok_dir / "daily_eval_report.json").write_text(
            json.dumps({
                "1_test_subject": {
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                    "ref": "mem2.0",
                    "selection": {"selection_key": "daily_422"},
                },
                "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
                "3_question_results_and_accuracy": {
                    "overall_accuracy": {
                        "planned_questions": 422,
                        "succeeded_questions": 422,
                        "overall_mean_score_percent": 56.07,
                    }
                },
            }),
            encoding="utf-8",
        )
        code, err = self._req("POST", f"/api/daily/runs/{ok_bid}/delete", {})
        self.assertEqual(code, 409)
        self.assertIn("受保护", err["error"])
        self.assertTrue((self.reports / ok_bid).is_dir())

        code, res = self._req("POST", f"/api/daily/runs/{ok_bid}/delete", {"confirm_batch_id": ok_bid})
        self.assertEqual(code, 200)
        self.assertTrue(res["deleted"])
        self.assertFalse((self.reports / ok_bid).exists())

    def test_routine_targets_missing_model_profile_fallback_and_sweep_batch_metadata(self):
        from evaluation.control import daily_trigger

        # 1. A daily_routine SystemProfile pointing to a deleted/missing model profile
        # must fall back to default_mp instead of raising KeyError in /api/daily/runs.
        sp_dir = self.root / "system-profiles"
        sp_dir.mkdir(parents=True, exist_ok=True)
        # Seed profiles first via API, then corrupt one profile's preferred_model_profile_id.
        code, sp_list = self._req("GET", "/api/system-profiles")
        self.assertEqual(code, 200)
        first_sp = sp_list["profiles"][0]
        sp_file = sp_dir / f"{first_sp['id']}.json"
        raw_sp = json.loads(sp_file.read_text(encoding="utf-8"))
        raw_sp["daily_routine"] = True
        raw_sp["preferred_model_profile_id"] = "nonexistent-model-preset-id"
        sp_file.write_text(json.dumps(raw_sp), encoding="utf-8")

        targets = daily_trigger.routine_suite_targets(self.root, ROOT, bench=self.bench)
        matched = [t for t in targets if t["profile_id"] == first_sp["id"]]
        self.assertEqual(len(matched), 1)
        self.assertIsNotNone(matched[0]["model_profile"])
        self.assertIsNotNone(matched[0]["profile_metadata"])

        # 2. Completed profile_suite sweep/targeted batch preserves is_sweep, sampling_preset,
        # and stays isolated from formal daily routine even when running official mem2.0.
        sw_bid = "2026-12-07_11-15-00"
        sw_run = self.reports / sw_bid / "agent_memory__baseline_top50"
        sw_run.mkdir(parents=True, exist_ok=True)
        (sw_run / "daily_eval_report.json").write_text(
            json.dumps({
                "1_test_subject": {
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                    "ref": "mem2.0",
                    "selection": {"selection_key": "targeted"},
                },
                "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
                "3_question_results_and_accuracy": {
                    "overall_accuracy": {
                        "planned_questions": 20,
                        "succeeded_questions": 20,
                        "overall_mean_score_percent": 75.0,
                    }
                },
            }),
            encoding="utf-8",
        )
        shell_dir = self.root / "sweepshell01"
        shell_dir.mkdir(parents=True, exist_ok=True)
        (shell_dir / "task.json").write_text(
            json.dumps({
                "id": "sweepshell01",
                "status": "succeeded",
                "trigger_source": "profile_suite",
                "created_by": "admin",
                "daily_batch_id": sw_bid,
                "daily_target_id": "agent_memory__baseline_top50",
                "daily_run_dir": "agent_memory__baseline_top50",
                "daily_sampling_preset": "targeted",
                "daily_is_sweep": True,
                "config": dict(daily_console.DEFAULT),
            }),
            encoding="utf-8",
        )
        code, detail = self._req("GET", f"/api/daily/runs/{sw_bid}")
        self.assertEqual(code, 200)
        self.assertEqual(detail["trigger_source"], "profile_suite")
        self.assertTrue(detail["is_sweep"])
        self.assertEqual(detail["sampling_preset"], "targeted")
        self.assertFalse(detail["is_formal_daily"])
        self.assertEqual(detail["kind"], "custom_suite")

    def test_delete_rebuilds_daily_trend_queued_targeted_planned_and_explorer_meta(self):
        from evaluation.control import daily_trigger

        # 1. Deleting one batch while another formal batch remains immediately rebuilds daily-trend.html
        keep_bid = "2026-12-03_00-00-01"
        keep_dir = self.reports / keep_bid / "agent_memory__baseline_top50"
        keep_dir.mkdir(parents=True, exist_ok=True)
        (keep_dir / "daily_eval_report.json").write_text(
            json.dumps({
                "1_test_subject": {
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                    "ref": "mem2.0",
                    "selection": {"selection_key": "daily_422"},
                },
                "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
                "3_question_results_and_accuracy": {
                    "overall_accuracy": {
                        "planned_questions": 422,
                        "succeeded_questions": 422,
                        "overall_mean_score_percent": 55.6,
                    }
                },
            }),
            encoding="utf-8",
        )
        drop_bid = "2026-12-07_09-00-00"
        (self.reports / drop_bid / "agent_memory__baseline_top50").mkdir(parents=True, exist_ok=True)
        code, res = self._req("POST", f"/api/daily/runs/{drop_bid}/delete", {})
        self.assertEqual(code, 200)
        self.assertTrue(res["deleted"])
        self.assertTrue((self.reports / "daily-trend.html").is_file())
        self.assertTrue((self.reports / "daily-trend.json").is_file())

        # 2. Queued placeholder target in active targeted profile_suite uses linked task planned=5
        # and sets is_formal_daily=False.
        q_bid = "2026-12-07_11-35-00"
        q_tid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        q_folder = self.root / q_tid
        q_folder.mkdir(parents=True, exist_ok=True)
        (q_folder / "task.json").write_text(
            json.dumps({
                "id": q_tid,
                "created": "2026-12-07T03:35:00+00:00",
                "started": "2026-12-07T03:35:05+00:00",
                "status": "queued",
                "planned": 5,
                "completed": 0,
                "trigger_source": "profile_suite",
                "daily_batch_id": q_bid,
                "daily_target_id": "agent_memory__targeted_arm",
                "daily_run_dir": "agent_memory__targeted_arm",
                "daily_sampling_preset": "targeted",
                "sut_revision": "ed2677c270ef1234",
                "sut_source_resolved": {"ref": "mem2.0", "short_commit": "ed2677c270ef"},
                "config": dict(daily_console.DEFAULT),
            }),
            encoding="utf-8",
        )
        linked = daily_trigger._linked_console_tasks_map(self.root)
        batch = daily_trigger._batch_sort_and_aggregate(
            q_bid,
            None,
            is_active=True,
            active_status={
                "active": True,
                "can_stop": True,
                "phase": "running",
                "is_official_main": False,
                "sampling_preset": "targeted",
                "trigger_source": "profile_suite",
                "planned_targets": ["agent_memory__targeted_arm"],
                "sut_source": {"repo_url": "", "repo_label": "openJiuwen/agent-memory", "ref": "mem2.0"},
            },
            suite_targets_by_id={},
            linked_map=linked,
        )
        self.assertEqual(batch["targets"][0]["status"], "queued")
        self.assertEqual(batch["targets"][0]["planned"], 5)
        self.assertFalse(batch["targets"][0]["is_formal_daily"])

        # 3. /api/explorer exposes rich task metadata for Memory Inspector picker
        code, exp = self._req("GET", "/api/explorer")
        self.assertEqual(code, 200)
        entry = next((x for x in exp["tasks"] if x["id"] == q_tid), None)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["daily_batch_id"], q_bid)
        self.assertEqual(entry["trigger_source"], "profile_suite")
        self.assertEqual(entry["planned"], 5)
        self.assertEqual(entry["commit"], "ed2677c270ef")
        self.assertEqual(entry["sut_ref"], "mem2.0")

    def test_profile_suite_competitors_excluded_from_official_daily_and_unexpanded_env_ignored(self):
        from daily_runner import build_daily_trend
        from evaluation.control import console_profiles

        # 1. Batch with non-official agent_memory + competitors (like 2026-12-07_10-54-24)
        # must exclude ALL targets (including competitors) from official_only catalog and daily trend.
        def _write_report(batch_id: str, run_name: str, subject_id: str, subject_name: str, score: float, extra_s1=None):
            d = self.reports / batch_id / run_name
            d.mkdir(parents=True, exist_ok=True)
            s1 = {
                "subject_id": subject_id,
                "subject_name": subject_name,
                "subject_type": "agent_memory" if subject_id == "agent_memory" else "competitor",
                "selection": {"selection_key": "daily-v1-422"},
                **(extra_s1 or {}),
            }
            (d / "daily_eval_report.json").write_text(
                json.dumps({
                    "1_test_subject": s1,
                    "2_config_group": {"config_group": run_name.split("__", 1)[-1], "primary_cutoff": 50},
                    "3_question_results_and_accuracy": {
                        "overall_accuracy": {
                            "planned_questions": 422,
                            "succeeded_questions": 422,
                            "overall_mean_score_percent": score,
                        }
                    },
                    "4_question_token_usage_by_stage": {"totals_by_stage": {"all_llm": {}, "all_embedding": {}}},
                    "6_cache_hit_rate_stats": {"llm_cache": {}, "embedding_cache": {}},
                }),
                encoding="utf-8",
            )

        # Formal daily baseline (should stay in official_only and primary_rows)
        formal_bid = "2026-12-05_00-00-13"
        _write_report(
            formal_bid,
            "agent_memory__baseline_top50",
            "agent_memory",
            "Agent Memory",
            56.07,
            {"repository": "https://gitcode.com/openJiuwen/agent-memory.git", "ref": "mem2.0", "is_official_main": True},
        )
        _write_report(formal_bid, "resurface__resurface_default_top50", "resurface", "Resurface", 64.79)

        # Comparison suite with non-official agent_memory + competitors (must be excluded wholly)
        comp_bid = "2026-12-07_10-54-24"
        _write_report(
            comp_bid,
            "agent_memory__baseline_top50",
            "agent_memory",
            "Agent Memory",
            57.49,
            {"repository": "https://gitcode.com/openJiuwen/agent-memory.git", "ref": "mem2.0", "is_official_main": False, "is_custom_branch": True},
        )
        _write_report(comp_bid, "resurface__resurface_default_top50", "resurface", "Resurface", 64.79)
        _write_report(comp_bid, "mnemotree__mnemotree_default_top50", "mnemotree", "mnemotree", 68.4)

        # Competitor-only comparison suite marked via .console-suite/suite.json (must also be excluded)
        comp_only_bid = "2026-12-07_14-00-00"
        _write_report(comp_only_bid, "resurface__resurface_default_top50", "resurface", "Resurface", 64.79)
        cs_dir = self.reports / comp_only_bid / ".console-suite"
        cs_dir.mkdir(parents=True, exist_ok=True)
        (cs_dir / "suite.json").write_text(
            json.dumps({"trigger_source": "profile_suite", "is_official_main": False, "targets": []}),
            encoding="utf-8",
        )

        code, cat = self._req("GET", "/api/daily-reports?official_only=1")
        self.assertEqual(code, 200)
        dates = [d["date"] for d in cat["days"]]
        self.assertIn(formal_bid, dates)
        self.assertNotIn(comp_bid, dates)
        self.assertNotIn(comp_only_bid, dates)

        trend = build_daily_trend(self.reports)
        primary_batches = {r["batch_id"] for r in trend["primary_rows"]}
        self.assertIn(formal_bid, primary_batches)
        self.assertNotIn(comp_bid, primary_batches)
        self.assertNotIn(comp_only_bid, primary_batches)

        # 2. Unexpanded shell command substitutions in local.env or process env are ignored
        env_path = self.bench / "mem_test_kit" / "local-mini8" / "local.env"
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text(
            'export EMBED_API_KEY="$(awk -F= \'/^KEY=/{print $2}\' foo)"\n'
            'export EMBED_BASE_URL="https://api.siliconflow.cn/v1"\n',
            encoding="utf-8",
        )
        merged = console_profiles.effective_credential_env(
            {"EMBED_API_KEY": "$(awk foo)"},
            kit=self.bench / "isolated-kit",
            bench=self.bench,
        )
        self.assertNotIn("EMBED_API_KEY", merged)
        self.assertEqual(merged.get("EMBED_BASE_URL"), "https://api.siliconflow.cn/v1")


if __name__ == "__main__":
    unittest.main()
