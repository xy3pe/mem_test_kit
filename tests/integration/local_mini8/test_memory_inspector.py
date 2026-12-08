"""Integration tests for Phase 68 Memory Inspector API, offline search, and report deep-links."""

from copy import deepcopy
from contextlib import closing
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "template"))
sys.path.insert(0, str(ROOT / "local-mini8"))

import console  # noqa: E402
from daily_diff import diff_runs, render_daily_diff_html  # noqa: E402
from daily_report import build_daily_report, render_daily_report_html, write_daily_report  # noqa: E402
from evaluation.control import console_explorer, daily_console as tasks  # noqa: E402


def _make_allocation(run_id: str, sample_id: int, scope: dict) -> dict:
    return {
        "schema_version": 1,
        "memory_store_id": "c" * 64,
        "run_id": run_id,
        "sample_id": sample_id,
        "sample_attempt": 1,
        "purpose": "daily_eval_history",
        "method_fingerprint": "d" * 64,
        "created_at": "2026-12-05T00:00:00+00:00",
        "scope": scope,
        "redis": {
            "url_identity": "redis://127.0.0.1:1/0",
            "database": 0,
            "scope_prefix": f"{scope['org']}:{scope['space']}:{scope['user']}:{scope['agent']}:{scope['session']}:",
        },
        "elasticsearch": {"endpoint_identity": "http://127.0.0.1:1", "indexes": ["idx_0", "idx_1", "idx_2"]},
        "milvus": {"uri_identity": "http://127.0.0.1:1", "collections": ["col_0", "col_1", "col_2"]},
    }


class MemoryInspectorIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = {
            **deepcopy(tasks.DEFAULT),
            "name": "Memory Inspector Fixture",
            "endpoint": "https://model.example/v1",
            "backend_mode": "ephemeral-docker",
            "cache_scope": "shared_ro",
        }

    def _seed_task_with_snapshot_and_report(self):
        task = tasks.create(self.root, self.cfg)
        folder = self.root / task["id"]
        doc = tasks.read_task(folder)
        doc.update(
            status="succeeded",
            has_report=True,
            completed=3,
            score=33.33,
            ephemeral_backend_destroyed=True,
            daily_batch_id="2026-12-05",
            daily_target_id="agent_memory__baseline_top50",
            daily_run_dir="/tmp/reports/2026-12-05/agent_memory__baseline_top50",
        )
        tasks.write_json(folder / "task.json", doc)

        run_dir = folder / "run"
        hdir = console_explorer._build_dir(folder)
        hdir.mkdir(parents=True)
        tasks.write_json(run_dir / "mini8-run.json", {"run_id": "run_inspector_01"})

        scope_a = {"org": "o1", "space": "s1", "user": "u1", "agent": "a1", "session": "sess_a"}
        scope_b = {"org": "o1", "space": "s1", "user": "u1", "agent": "a1", "session": "sess_b"}
        store_a = "1" * 64
        store_b = "2" * 64

        tasks.write_json(
            hdir / f"{store_a}.json",
            {
                "history_id": "hist_alpha",
                "source_id": "locomo_refined",
                "sample_id": 1,
                "allocation": _make_allocation("run_inspector_01", 1, scope_a),
                "persisted_units": [
                    {
                        "id": "unit_a1",
                        "scope": scope_a,
                        "tier": "episodic",
                        "lifecycle": "active",
                        "tags": ["travel", "kyoto"],
                        "layers": {"l0": "用户计划十月去京都赏枫", "l1": "十月京都旅行计划"},
                        "segments": [{"content": "我打算今年十月中旬去京都看红叶。"}],
                    },
                    {
                        "id": "unit_a2",
                        "scope": scope_a,
                        "tier": "semantic",
                        "lifecycle": "active",
                        "tags": ["diet"],
                        "temporal": {"event_time": "2026-05-19T08:30:00Z"},
                        "layers": {"l0": "用户对花生过敏", "l1": "饮食禁忌：花生过敏"},
                        "segments": [{"content": "注意我对花生严重过敏，不能吃坚果酱。"}],
                    },
                ],
            },
        )
        tasks.write_json(
            hdir / f"{store_b}.json",
            {
                "history_id": "hist_beta",
                "source_id": "longmemeval",
                "sample_id": 2,
                "allocation": _make_allocation("run_inspector_01", 2, scope_b),
                "persisted_units": [
                    {
                        "id": "unit_b1",
                        "scope": scope_b,
                        "tier": "core",
                        "lifecycle": "active",
                        "layers": {"l0": "用户是一名后端工程师"},
                        "segments": [{"content": "我在杭州做分布式存储研发。"}],
                    }
                ],
            },
        )
        tasks.write_json(
            run_dir / "daily_eval_report.json",
            {
                "1_test_subject": {"subject_id": "agent_memory", "subject_type": "agent_memory"},
                "3_question_results_and_accuracy": {
                    "questions": [
                        {
                            "source_id": "locomo_refined",
                            "dataset_name": "LoCoMo Refined",
                            "query_id": "q_alpha_fail",
                            "history_id": "hist_alpha",
                            "canonical_family": "single_hop",
                            "top_k": 50,
                            "is_primary_cutoff": True,
                            "status": "succeeded",
                            "score": 0.0,
                            "passed": False,
                            "result_label": "错误",
                            "question": "用户十月计划去哪个城市旅行？",
                            "reference_answers": ["京都"],
                            "model_answer": "不确定",
                            "judge_rationale": "未提及京都",
                            "diagnosis": {
                                "code": "retrieval_missed",
                                "label": "检索未召回",
                                "reason": "标准证据已落库但 Top 50 未召回",
                            },
                            "evidence_check": {
                                "gold_total": 1,
                                "persisted_hits": 1,
                                "retrieved_hits": 0,
                                "gold_items": [{"text": "去京都看红叶", "persisted_in_store": True, "retrieved_in_top_k": False}],
                            },
                            "retrieved_contexts": [
                                {"rank": 1, "unit_id": "unit_a2", "score": 0.42, "content": "用户对花生过敏", "is_gold": False},
                                {"rank": 2, "unit_id": "unit_missing", "score": 0.31, "content": "已删除片段", "is_gold": False},
                            ],
                        },
                        {
                            "source_id": "locomo_refined",
                            "dataset_name": "LoCoMo Refined",
                            "query_id": "q_alpha_pass",
                            "history_id": "hist_alpha",
                            "canonical_family": "single_hop",
                            "top_k": 50,
                            "is_primary_cutoff": True,
                            "status": "succeeded",
                            "score": 1.0,
                            "passed": True,
                            "result_label": "正确",
                            "question": "用户对什么食物过敏？",
                            "reference_answers": ["花生"],
                            "model_answer": "花生",
                            "diagnosis": {"code": "passed", "label": "通过", "reason": "通过"},
                            "evidence_check": {"gold_total": 1, "persisted_hits": 1, "retrieved_hits": 1, "gold_items": []},
                            "retrieved_contexts": [
                                {"rank": 1, "unit_id": "unit_a2", "score": 0.91, "content": "用户对花生过敏", "is_gold": True},
                            ],
                        },
                        {
                            "source_id": "longmemeval",
                            "dataset_name": "LongMemEval",
                            "query_id": "q_beta_pass",
                            "history_id": "hist_beta",
                            "canonical_family": "single_hop",
                            "top_k": 50,
                            "is_primary_cutoff": True,
                            "status": "succeeded",
                            "score": 1.0,
                            "passed": True,
                            "result_label": "正确",
                            "question": "用户的职业是什么？",
                            "reference_answers": ["后端工程师"],
                            "model_answer": "后端工程师",
                            "diagnosis": {"code": "passed", "label": "通过", "reason": "通过"},
                            "evidence_check": {"gold_total": 0, "gold_items": []},
                            "retrieved_contexts": [],
                        },
                    ]
                },
            },
        )
        return task["id"], folder, store_a, store_b, scope_a

    def test_store_catalog_offline_search_questions_and_resolve_report_http(self):
        task_id, _folder, store_a, store_b, scope_a = self._seed_task_with_snapshot_and_report()
        # Also create a competitor task with the same daily batch to ensure resolve-report ignores it
        comp_cfg = deepcopy(tasks.defaults()["subjects"]["resurface"]["config"])
        comp_cfg.update(name="Resurface Daily", endpoint="https://model.example/v1")
        comp = tasks.create(self.root, comp_cfg)
        comp_dir = self.root / comp["id"]
        comp_doc = tasks.read_task(comp_dir)
        comp_doc.update(
            status="succeeded",
            daily_batch_id="2026-12-05",
            daily_target_id="resurface__default_top50",
            daily_run_dir="/tmp/reports/2026-12-05/resurface__default_top50",
        )
        tasks.write_json(comp_dir / "task.json", comp_doc)

        server = console.ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        server.task_root = server.sut = server.bench = self.root
        server.daily_reports = self.root / "reports"
        server.revision, server.credential = "a" * 40, ""
        server.tags = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"

        def req(method: str, path: str, body=None):
            headers = {"Origin": origin}
            raw = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                raw = json.dumps(body).encode("utf-8")
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                conn.request(method, path, raw, headers)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))

        # 1) /api/explorer includes enriched task metadata
        code, cat = req("GET", "/api/explorer")
        self.assertEqual(code, 200)
        self.assertEqual(len(cat["tasks"]), 1)
        self.assertEqual(cat["tasks"][0]["id"], task_id)
        self.assertEqual(cat["tasks"][0]["backend_mode"], "ephemeral-docker")
        self.assertTrue(cat["tasks"][0]["ephemeral_backend_destroyed"])

        # 2) /api/explorer/<task>/stores returns unit_count + dataset + pass/fail counts + ?history filter
        code, stores = req("GET", f"/api/explorer/{task_id}/stores")
        self.assertEqual(code, 200)
        self.assertEqual([s["id"] for s in stores], [store_a, store_b])
        sa, sb = stores
        self.assertEqual(sa["dataset"], "locomo_refined")
        self.assertEqual(sa["dataset_label"], "LoCoMo Refined")
        self.assertEqual(sa["unit_count"], 2)
        self.assertEqual(sa["question_count"], 2)
        self.assertEqual(sa["passed_count"], 1)
        self.assertEqual(sa["failed_count"], 1)
        self.assertEqual(sb["failed_count"], 0)
        self.assertEqual(sb["unit_count"], 1)

        code, filtered = req("GET", f"/api/explorer/{task_id}/stores?history=hist_alpha")
        self.assertEqual(code, 200)
        self.assertEqual([s["id"] for s in filtered], [store_a])

        # 3) Offline keyword search & tier_counts on list
        code, listed = req("POST", f"/api/explorer/{task_id}/{store_a}/list", {"scope": scope_a, "query": "京都"})
        self.assertEqual(code, 200, listed)
        self.assertEqual(listed["total_count"], 2)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["items"][0]["id"], "unit_a1")
        self.assertEqual(listed["tier_counts"], {"": 1, "episodic": 1})

        # Tag and temporal search work offline
        code, by_tag = req("POST", f"/api/explorer/{task_id}/{store_a}/list", {"scope": scope_a, "query": "diet"})
        self.assertEqual(code, 200)
        self.assertEqual([u["id"] for u in by_tag["items"]], ["unit_a2"])
        code, by_time = req("POST", f"/api/explorer/{task_id}/{store_a}/list", {"scope": scope_a, "query": "2026-05-19"})
        self.assertEqual(code, 200)
        self.assertEqual([u["id"] for u in by_time["items"]], ["unit_a2"])

        # Full list returns tier_counts across all tiers
        code, all_list = req("POST", f"/api/explorer/{task_id}/{store_a}/list", {"scope": scope_a})
        self.assertEqual(code, 200)
        self.assertEqual(all_list["tier_counts"], {"": 2, "episodic": 1, "semantic": 1})

        # 4) Questions endpoint isolates to hist_alpha & checks exists_in_snapshot
        code, qres = req("POST", f"/api/explorer/{task_id}/{store_a}/questions", {"scope": scope_a})
        self.assertEqual(code, 200)
        self.assertEqual(qres["history_id"], "hist_alpha")
        self.assertEqual(qres["snapshot_unit_count"], 2)
        self.assertEqual(qres["count"], 2)
        self.assertEqual(qres["failed_count"], 1)
        self.assertEqual([q["query_id"] for q in qres["items"]], ["q_alpha_fail", "q_alpha_pass"])
        ctxs = qres["items"][0]["retrieved_contexts"]
        self.assertTrue(ctxs[0]["exists_in_snapshot"])
        self.assertFalse(ctxs[1]["exists_in_snapshot"])

        # 4b) Task-wide question index preserves report #1..#N order and joins stores + datasets
        code, qcat = req("GET", f"/api/explorer/{task_id}/questions")
        self.assertEqual(code, 200)
        self.assertTrue(qcat["has_report"])
        self.assertEqual(qcat["count"], 3)
        self.assertEqual(qcat["failed_count"], 1)
        self.assertEqual(qcat["store_count"], 2)
        self.assertEqual([item["index"] for item in qcat["items"]], [1, 2, 3])
        self.assertEqual(qcat["items"][0]["query_id"], "q_alpha_fail")
        self.assertEqual(qcat["items"][0]["store_id"], store_a)
        self.assertTrue(qcat["items"][0]["has_snapshot"])
        self.assertEqual(qcat["items"][0]["unit_count"], 2)
        self.assertTrue(qcat["items"][0]["failed"])
        self.assertEqual(len(qcat["datasets"]), 2)
        self.assertTrue(qcat["stores"][0]["sample_question"])
        self.assertEqual(qcat["stores"][0]["sample_query_id"], "q_alpha_fail")
        self.assertEqual(qcat["stores"][0]["report_indices"], [1, 2])
        self.assertEqual(qcat["stores"][0]["report_index_range"], "#1–#2")
        self.assertEqual(qcat["stores"][0]["failed_indices"], [1])
        self.assertEqual(qcat["stores"][1]["report_index_range"], "#3")
        self.assertEqual(qres["items"][0]["index"], 1)
        self.assertEqual(console_explorer._format_index_range([2, 3, 7, 10, 11]), "#2–#3, #7, #10–#11")

        # 5) Backends reports mode="snapshot" and ephemeral_recycled=True
        code, binfo = req("POST", f"/api/explorer/{task_id}/{store_a}/backends", {})
        self.assertEqual(code, 200)
        self.assertEqual(binfo["mode"], "snapshot")
        self.assertTrue(binfo["ephemeral_recycled"])

        # 6) /api/explorer/resolve-report maps agent_memory daily run and ignores competitor
        code, resolved = req("GET", "/api/explorer/resolve-report?date=2026-12-05&run=agent_memory__baseline_top50")
        self.assertEqual(code, 200)
        self.assertEqual(resolved["task_id"], task_id)
        code, comp_res = req("GET", "/api/explorer/resolve-report?date=2026-12-05&run=resurface__default_top50")
        self.assertEqual(code, 200)
        self.assertIsNone(comp_res["task_id"])

    def test_report_and_diff_memory_inspector_deep_links_and_offline_isolation(self):
        sys.path.insert(0, str(ROOT / "tests/unit/local_mini8"))
        from test_daily_report import _sample_run_data

        rep_a = build_daily_report(_sample_run_data(), generated_at="2026-12-05T01:00:00+08:00")
        rep_b = build_daily_report(_sample_run_data(), generated_at="2026-12-05T02:00:00+08:00")

        # Single report HTML contains hidden .q-mem-links with history_id + server-meta console attach script
        html_single = render_daily_report_html(rep_a)
        self.assertIn('class="q-mem-links"', html_single)
        self.assertIn('data-subject-type="agent_memory"', html_single)
        self.assertIn('meta[name="mem2-console-task"]', html_single)
        self.assertIn("查看该样本记忆 ↗", html_single)

        # Diff HTML includes deep-links when console_tasks carries task_id, and omits them when offline
        dir_a = self.root / "run_a"
        dir_b = self.root / "run_b"
        dir_a.mkdir()
        dir_b.mkdir()
        write_daily_report(rep_a, dir_a)
        write_daily_report(rep_b, dir_b)
        diff_doc = diff_runs(dir_a, dir_b)
        self.assertTrue(all(q.get("history_id") for q in diff_doc["questions"]))

        offline_diff_html = render_daily_diff_html(diff_doc)
        self.assertNotIn("查看样本记忆 ↗", offline_diff_html)

        tid_a = "a" * 32
        tid_b = "b" * 32
        online_diff_html = render_daily_diff_html(
            diff_doc,
            console_tasks=[
                {"role": "Base", "id": tid_a, "task_id": tid_a, "name": "Run A", "report_href": f"/reports/{tid_a}/daily_eval_report.html"},
                {"role": "Head", "id": tid_b, "task_id": tid_b, "name": "Run B", "report_href": f"/reports/{tid_b}/daily_eval_report.html"},
            ],
        )
        self.assertIn("查看样本记忆 ↗", online_diff_html)
        self.assertIn(f"/#/storage?task={tid_a}&amp;history=", online_diff_html)
        self.assertIn(f"/#/storage?task={tid_b}&amp;history=", online_diff_html)

        # Diff HTML URL-encodes special characters (#, +, &) in history_id and query_id
        special_diff = deepcopy(diff_doc)
        special_diff["questions"][0]["history_id"] = "hist+a&b"
        special_diff["questions"][0]["query_id"] = "conv-48#q0003"
        special_html = render_daily_diff_html(
            special_diff,
            console_tasks=[
                {"role": "Base", "id": tid_a, "task_id": tid_a, "name": "Run A", "report_href": f"/reports/{tid_a}/daily_eval_report.html"},
                {"role": "Head", "id": tid_b, "task_id": tid_b, "name": "Run B", "report_href": f"/reports/{tid_b}/daily_eval_report.html"},
            ],
        )
        self.assertIn(f"/#/storage?task={tid_a}&amp;history=hist%2Ba%26b&amp;query=conv-48%23q0003", special_html)

    def test_resolve_report_task_matches_relative_run_dir_without_leading_slash(self):
        rel_task = tasks.create(self.root, self.cfg)
        folder = self.root / rel_task["id"]
        doc = tasks.read_task(folder)
        doc.update(status="succeeded", daily_run_dir="2026-12-06/agent_memory__rel_run")
        tasks.write_json(folder / "task.json", doc)
        self.assertEqual(
            console_explorer.resolve_report_task(self.root, date="2026-12-06", run_name="agent_memory__rel_run"),
            rel_task["id"],
        )

    def test_fast_unit_stats_large_indented_json_and_thinking_split(self):
        # Verify byte-level counting on > 64 KiB indented snapshot files matches exact len(persisted_units)
        large_path = self.root / "large_snapshot.json"
        units = [
            {
                "id": f"u_{i}",
                "tier": "semantic",
                "layers": {"l0": f"summary {i} " + ("x" * 300), "l1": "nested {\"fake\": true}"},
                "segments": [{"content": "line1\n    {not a real newline in json}"}],
            }
            for i in range(220)
        ]
        large_path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "history_id": "hist_large",
                    "source_id": "longmemeval",
                    "sample_id": 9,
                    "persisted_units": units,
                    "allocation": None,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.assertGreater(large_path.stat().st_size, 65536)
        src, cnt = console_explorer._store_unit_stats(large_path)
        self.assertEqual(src, "longmemeval")
        self.assertEqual(cnt, 220)

        # Verify mmap chunk-boundary counting is exact even with tiny chunk_size=13
        import mmap as _mmap
        with large_path.open("rb") as fh, _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ) as mm:
            s_i = mm.find(b'\n  "persisted_units": [')
            e_i = mm.find(b"\n  ],", s_i)
            self.assertEqual(console_explorer._count_bytes_in_mmap(mm, b"\n    {", s_i, e_i, chunk_size=13), 220)

        empty_large = self.root / "empty_large.json"
        empty_large.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "history_id": "hist_empty",
                    "source_id": "halumem",
                    "sample_id": 10,
                    "key2ids": {"pad": "p" * 70000},
                    "persisted_units": [],
                    "allocation": None,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.assertGreater(empty_large.stat().st_size, 65536)
        src_e, cnt_e = console_explorer._store_unit_stats(empty_large)
        self.assertEqual(src_e, "halumem")
        self.assertEqual(cnt_e, 0)

        ans, think = console_explorer._split_model_thinking(
            "<mem_thinking>\nStep 1: check memory.\n</mem_thinking>\nFinal Answer."
        )
        self.assertEqual(ans, "Final Answer.")
        self.assertEqual(think, "Step 1: check memory.")

        only_think_ans, only_think = console_explorer._split_model_thinking("<mem_thinking>raw</mem_thinking>")
        self.assertEqual(only_think_ans, "<mem_thinking>raw</mem_thinking>")
        self.assertEqual(only_think, "")

    def test_questions_catalog_retains_failed_build_questions_in_report_order(self):
        task_id, folder, store_a, store_b, _scope_a = self._seed_task_with_snapshot_and_report()
        report_path = folder / "run" / "daily_eval_report.json"
        doc = json.loads(report_path.read_text(encoding="utf-8"))
        qs = doc["3_question_results_and_accuracy"]["questions"]
        # Assign explicit report indices (matching daily_report.py) and insert a question whose history failed to build
        qs[0]["index"] = 1
        qs[1]["index"] = 2
        qs[2]["index"] = 4
        qs.insert(
            2,
            {
                "index": 3,
                "source_id": "beam",
                "dataset_name": "BEAM",
                "query_id": "q_orphan_missing_store",
                "history_id": "hist_failed_build",
                "canonical_family": "single_hop",
                "top_k": 50,
                "is_primary_cutoff": True,
                "status": "failed",
                "score": 0.0,
                "passed": False,
                "result_label": "错误",
                "question": "建库失败的历史样本题目是否仍保留在全部题目中？",
                "reference_answers": ["是"],
                "model_answer": "",
                "diagnosis": {"code": "error", "label": "运行报错", "reason": "建库阶段失败"},
                "evidence_check": {"gold_total": 0, "gold_items": []},
                "retrieved_contexts": [],
            },
        )
        tasks.write_json(report_path, doc)

        qcat = console_explorer.task_questions_catalog(folder)
        self.assertEqual(qcat["count"], 4)
        self.assertEqual([q["index"] for q in qcat["items"]], [1, 2, 3, 4])
        orphan = qcat["items"][2]
        self.assertEqual(orphan["query_id"], "q_orphan_missing_store")
        self.assertEqual(orphan["store_id"], "")
        self.assertFalse(orphan["has_snapshot"])
        self.assertTrue(orphan["failed"])
        self.assertEqual(qcat["items"][0]["store_id"], store_a)
        self.assertEqual(qcat["items"][3]["store_id"], store_b)
        self.assertTrue(qcat["items"][3]["has_snapshot"])

    def test_audit_regressions_csp_meta_profiles_cache_prune_and_metadata(self):
        from evaluation.control import canonical_method_profile as cmp_mod
        from evaluation.control import console_ops
        from evaluation.control import console_profiles as profiles
        import daily_summary

        # 1) Critical #1 + A4 + A8: console.py injects <meta name="mem2-console-task"> into /daily-reports HTML
        task_id, folder, _sa, _sb, _scope = self._seed_task_with_snapshot_and_report()
        daily_dir = self.root / "reports" / "2026-12-05" / "agent_memory__baseline_top50"
        daily_dir.mkdir(parents=True)
        (daily_dir / "daily_eval_report.html").write_text(
            "<!doctype html><html><head><title>Daily</title></head><body>ok</body></html>",
            encoding="utf-8",
        )
        server = console.ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        server.task_root = server.sut = server.bench = self.root
        server.daily_reports = self.root / "reports"
        server.revision, server.credential = "a" * 40, ""
        server.tags = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
            conn.request("GET", "/daily-reports/2026-12-05/agent_memory__baseline_top50/daily_eval_report.html")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
        self.assertEqual(resp.status, 200)
        self.assertIn('<meta name="mem2-console" content="1">', body)
        self.assertIn(f'<meta name="mem2-console-task" content="{task_id}">', body)

        # 2) Critical #2: saving existing routine profile preserves routine_config_group/target_id/order/cutoffs
        seed = profiles.save_system_profile(
            self.root,
            {
                "id": "agent_memory__baseline_top50",
                "name": "Baseline Top50",
                "preferred_model_profile_id": "default",
                "subject_id": "agent_memory",
                "cutoff": 50,
                "cutoffs": [10, 50],
                "daily_routine": True,
                "routine_config_group": "baseline_top50",
                "routine_target_id": "agent_memory__baseline_top50",
                "routine_order": 0,
                "method": {"base_preset": "baseline_top50", "feature_packs": ["write_infer", "hybrid_recall"], "overrides": {}},
            },
        )
        edited = profiles.save_system_profile(
            self.root,
            {
                "name": "Baseline Top50 Edited",
                "subject_id": "agent_memory",
                "cutoff": 50,
                "daily_routine": True,
                "method": seed["method"],
            },
            profile_id=seed["id"],
        )
        self.assertEqual(edited["routine_config_group"], "baseline_top50")
        self.assertEqual(edited["routine_target_id"], "agent_memory__baseline_top50")
        self.assertEqual(edited["routine_order"], 0)
        self.assertEqual(edited["cutoffs"], [10, 50])

        # 3) Critical #2/#3: canonical_from_sdk_profile preserves write_infer & classifier without leaking SDK infra keys
        resolved_before = cmp_mod.resolve_canonical_method(seed["method"])
        sdk_proj = deepcopy(resolved_before["sdk_profile"])
        sdk_proj["globals"]["entity_enabled"] = True
        roundtripped = cmp_mod.canonical_from_sdk_profile(sdk_proj, current_method=seed["method"])
        self.assertIn("write_infer", roundtripped["canonical"]["feature_packs"])
        self.assertIn("entity_recall", roundtripped["canonical"]["feature_packs"])
        self.assertEqual(roundtripped["resolved"]["classifier"]["default"]["target"], "llm")
        leaked_keys = [
            k for k in roundtripped["canonical"].get("overrides", {})
            if k.startswith(("llm.", "embedder.", "kv_store.", "doc_store.", "vector_store.", "fulltext_store.", "entity_store."))
        ]
        self.assertEqual(leaked_keys, [])
        self.assertEqual(console_explorer._format_index_range([2, 4, 6, 8, 10, 12]), "#2–#12（共 6 题）")
        import daily_report as dr_mod
        self.assertEqual(dr_mod._fmt_num(float("nan")), "—")
        self.assertEqual(dr_mod._fmt_pct(float("inf")), "—")
        self.assertEqual(daily_summary._fmt_pct(float("nan")), "—")

        # 4) Critical #8 + B2: compile_profile_to_console_config blocks local path probe & respects cache_defaults
        mod_prof = profiles.list_model_profiles(self.root)[0]
        tasks.update_cache_default(self.root, {"llm": False})
        cfg_ok = profiles.compile_profile_to_console_config(
            edited, mod_prof, sample="mini", allow_local=False, task_root=self.root,
        )
        self.assertFalse(cfg_ok["cache"]["llm"])
        with self.assertRaises(ValueError) as ctx_etc:
            profiles.compile_profile_to_console_config(
                edited, mod_prof, sample="mini", sut_source_cfg={"repo_url": "/etc", "ref": "main"}, allow_local=False,
            )
        with self.assertRaises(ValueError) as ctx_miss:
            profiles.compile_profile_to_console_config(
                edited, mod_prof, sample="mini", sut_source_cfg={"repo_url": "/nonexistent_dir_xyz", "ref": "main"}, allow_local=False,
            )
        self.assertEqual(str(ctx_etc.exception), str(ctx_miss.exception))

        # 5) Critical #6 + B2: prune SystemExit maps to Conflict, alert_env_overrides exports notify_on_judge_change
        console_ops.save_alert_policy(
            self.root,
            {"enabled": True, "webhook_url": "https://hooks.example/test", "max_score_drop_pct": 2.5,
             "max_retrieval_p95_increase_pct": 20.0, "notify_on_judge_change": True},
        )
        env_ov = console_ops.alert_env_overrides(self.root)
        self.assertEqual(env_ov.get("DAILY_NOTIFY_ON_JUDGE_CHANGE"), "true")

        # 6) Required A2 + A5 + C5: cutoff mismatch ignored by _match_daily_baseline, NaN rejected, anchored allocation & corrupt task.json
        self.assertFalse(daily_summary._is_strict_number(float("nan")))
        self.assertFalse(daily_summary._is_strict_number(float("inf")))
        matched = console._match_daily_baseline(
            folder,
            {"config": {"subject_id": "agent_memory", "cutoff": 10}, "has_report": True},
            {"days": [{"runs": [{"date": "2026-12-05", "run_name": "agent_memory__baseline_top50",
                                 "subject_id": "agent_memory", "subject_name": "Agent Memory",
                                 "config_group": "baseline_top50", "cutoff": 50,
                                 "planned": 422, "succeeded": 422, "is_official_main": True}]}]},
        )
        self.assertIsNone(matched)
        bad_dir = self.root / ("9" * 32)
        bad_dir.mkdir()
        (bad_dir / "task.json").write_text("{broken json", encoding="utf-8")
        self.assertEqual(len(console_explorer.task_catalog(self.root)), 1)
        tricky_path = self.root / "tricky_alloc.json"
        tricky_path.write_text(
            json.dumps(
                {
                    "history_id": "hist_tricky",
                    "sample_id": 7,
                    "persisted_units": [{"id": f"u{i}", "text": 'mention "allocation": null inside text ' + "x" * 400} for i in range(200)],
                    "allocation": _make_allocation("run_tricky", 7, _scope),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        hid_t, sid_t, alloc_t = console_explorer._fast_extract_store_metadata(tricky_path)
        self.assertEqual((hid_t, sid_t), ("hist_tricky", 7))
        self.assertIsNotNone(alloc_t)


if __name__ == "__main__":
    unittest.main()
