"""Integration tests for process-group cascade cleanup and time-boxed graceful reporting."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
TEMPLATE_DIR = REPO_ROOT / "template"
for _p in (str(TEMPLATE_DIR), str(MINI8_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.contracts.benchmark import (  # noqa: E402
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from evaluation.control.history_query_scheduler import (  # noqa: E402
    HistoryQueryScheduler,
    HistoryQueryWorkerPool,
)
from evaluation.storage.evaluation_jobs import EvaluationJobStore  # noqa: E402
from evaluation.storage.run_store import RunStore  # noqa: E402
from daily_report import (  # noqa: E402
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    build_daily_report,
    render_daily_report_html,
    render_daily_report_markdown,
)
import daily_runner  # noqa: E402
import run as mini8_run  # noqa: E402
import suite_config  # noqa: E402


class TimeboxGracefulReportTests(unittest.TestCase):
    def test_worker_pool_should_stop_drains_without_claiming_new_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run.sqlite3")
            store.register_run("run-tb", "fp", "dep", "1", status="running")
            job_store = EvaluationJobStore(store)
            scheduler = HistoryQueryScheduler("run-tb", job_store)
            histories = tuple(
                HistoryCase(
                    history_id=f"h-{idx}",
                    dataset_id="longmemeval",
                    source_version="v1",
                    context_profile_id="longmemeval_s",
                    scope_org="longmemeval",
                    scope_user=f"u-{idx}",
                    events=(
                        HistoryEvent(
                            event_id=f"h-{idx}:e0",
                            turn_id="t0",
                            session_id="s0",
                            role="user",
                            content=f"fact {idx}",
                            timestamp="2026-01-01T00:00:00+00:00",
                        ),
                    ),
                )
                for idx in range(5)
            )
            queries = tuple(
                QueryCase(
                    query_id=f"q-{idx}",
                    history_id=f"h-{idx}",
                    question=f"what is {idx}?",
                    canonical_family=TaskFamily.SINGLE_FACT_RECALL,
                    raw_family="single-session-user",
                    evaluation=EvaluationSpec(
                        profile_id="longmemeval-cleaned-2025-09",
                        qa_prompt_profile_id="daily-native-v1",
                    ),
                )
                for idx in range(5)
            )
            counts = {TaskFamily.SINGLE_FACT_RECALL.value: 5}
            bundle = SelectedBenchmarkBundle(
                source_id="longmemeval",
                source_version="v1",
                mapping_version="m1",
                context_profile=ContextProfile("longmemeval_s", "s", None),
                sampling_algorithm_version="query-first-balanced-v2",
                histories=histories,
                queries=queries,
                diagnostics=SelectionDiagnostics(
                    requested_query_count_by_family=counts,
                    eligible_query_count_by_family=counts,
                    actual_query_count_by_family=counts,
                    candidate_history_count_by_family=counts,
                    selected_history_count_by_family=counts,
                    selected_history_count=5,
                    history_reuse_count=0,
                    sampling_algorithm_version="query-first-balanced-v2",
                    mapping_version="m1",
                    context_profile_id="longmemeval_s",
                    random_tie_break_digest="0" * 64,
                ),
            )
            scheduler.enqueue_bundle(bundle)

            executed: list[tuple[str, str]] = []
            pool = HistoryQueryWorkerPool(
                scheduler,
                lambda job: (executed.append((job.kind, job.history_id)) or "succeeded"),
                workers=1,
                lease_seconds=30.0,
                poll_seconds=0.05,
                should_stop=lambda: len(executed) >= 2,
            )
            pool.run()
            snapshot = scheduler.status()
            self.assertEqual(len(executed), 2)
            self.assertEqual(snapshot.succeeded, 2)
            self.assertEqual(snapshot.queued, 8)
            self.assertEqual(snapshot.failed, 0)

    def test_run_launcher_with_timebox_kills_entire_process_group_zero_orphans(self) -> None:
        """Spawns a child that spawns a sleeping grandchild; hard deadline must kill BOTH."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pid_file = tmp_path / "grandchild.pid"
            child_script = tmp_path / "spawn_tree.py"
            child_script.write_text(
                "\n".join(
                    [
                        "import subprocess, sys, time",
                        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])",
                        f"open({str(pid_file)!r}, 'w').write(str(gc.pid))",
                        "time.sleep(60)",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            hard_deadline = time.time() + 1.2
            rc, time_boxed = mini8_run._run_launcher_with_timebox(
                [sys.executable, str(child_script)],
                tmp_path,
                hard_deadline_epoch=hard_deadline,
            )
            self.assertTrue(time_boxed)
            self.assertEqual(rc, 3)
            self.assertTrue(pid_file.is_file(), "Grandchild should have started before deadline")
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Wait briefly for kernel reap and verify grandchild is gone.
            deadline = time.time() + 3.0
            alive = True
            while time.time() < deadline:
                try:
                    os.kill(gc_pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.1)
            self.assertFalse(alive, f"Grandchild PID {gc_pid} leaked as orphan!")

    def test_run_daily_suite_handles_timebox_exit_3_and_skips_remaining_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reports_root = tmp_path / "reports"
            suite = suite_config.load_suite_config(
                MINI8_DIR / "daily_suite.yml",
                env={"MINI8_SAMPLING_CONFIG": str(MINI8_DIR / "sampling.yml")},
            )
            seen_cmds: list[list[str]] = []

            def fake_exec(cmd, cwd, env):
                cmd_list = list(cmd)
                seen_cmds.append(cmd_list)
                if "prepare" in cmd_list:
                    out_dir = Path(cmd_list[cmd_list.index("prepare") + 1])
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / "mini8-selection-manifest.json").write_text(
                        json.dumps({"config_sha256": "abc", "longmemeval_granularity": "turn"}),
                        encoding="utf-8",
                    )
                    return 0
                if "run" in cmd_list:
                    # Assert deadline args were passed
                    self.assertIn("--deadline-epoch", cmd_list)
                    self.assertIn("--hard-deadline-epoch", cmd_list)
                    time.sleep(0.05)
                    return 3
                return 0

            # Tiny budget so second target immediately hits soft_deadline and is skipped_time_boxed
            code, summary = daily_runner.run_daily_suite(
                suite,
                run_date="2026-12-02",
                reports_root=reports_root,
                target_ids=(
                    "agent_memory__baseline_top50",
                    "agent_memory__infer_false_keyword_top50",
                ),
                max_wall_hours=0.00001,  # ~0.036s
                timebox_grace_seconds=0.02,
                executor=fake_exec,
            )
            self.assertEqual(code, 3)
            self.assertTrue(summary["time_boxed"])
            statuses = {e["target_id"]: e["status"] for e in summary["entries"]}
            # First target either ran and returned 3 or already passed soft_deadline;
            # verify no target was marked failed.
            for st in statuses.values():
                self.assertIn(st, {"time_boxed", "skipped_time_boxed"})
            self.assertIn("skipped_time_boxed", statuses.values())

    def test_daily_report_renders_time_boxed_banner_in_json_md_and_html(self) -> None:
        data = SubjectRunData(
            subject={
                "subject_id": "agent_memory",
                "subject_name": "Agent Memory",
                "subject_type": "agent_memory",
                "completion_reason": "time_boxed",
                "time_limit_seconds": 28800.0,
            },
            config_group={
                "name": "baseline_top50",
                "cutoffs": [50],
                "primary_cutoff": 50,
                "llm": {"model": "DeepSeek-V4.1-Flash-1017", "thinking_enabled": False},
                "embedding": {"model": "BAAI/bge-m3", "dimensions": 1024},
            },
            selection={"selection_key": "daily-v1-422", "selection_digest": "deadbeef"},
            run_id="run-tb-1",
            run_date="2026-12-02",
            started_at="2026-12-02T00:00:00+08:00",
            finished_at="2026-12-02T08:00:00+08:00",
            total_wall_seconds=28800.0,
            cutoffs=(50,),
            primary_cutoff=50,
            histories=(
                HistoryInfo(history_id="h1", source_id="longmemeval", event_count=10),
            ),
            questions=(
                QuestionInfo(
                    query_id="q1",
                    history_id="h1",
                    source_id="longmemeval",
                    canonical_family="single_fact_recall",
                ),
            ),
            outcomes=(),
            events=(),
        )
        rep = build_daily_report(data)
        self.assertEqual(rep["1_test_subject"]["completion_reason"], "time_boxed")
        self.assertEqual(rep["1_test_subject"]["time_limit_seconds"], 28800.0)
        md = render_daily_report_markdown(rep)
        html = render_daily_report_html(rep)
        self.assertIn("time_boxed", md)
        self.assertIn("8.00h", md)
        self.assertIn("time_boxed", html)
        self.assertIn("8.00h", html)

    def test_timestamped_report_dir_works_across_run_trend_and_prune(self) -> None:
        from daily_prune import prune_reports_root

        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            old_dir = reports_root / "2026-11-20_09-30-00" / "agent_memory__baseline_top50"
            new_dir = reports_root / "2026-12-02_11-25-00" / "agent_memory__baseline_top50"
            for d in (old_dir, new_dir):
                d.mkdir(parents=True, exist_ok=True)
                (d / "daily_eval_report.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 4,
                            "1_test_subject": {
                                "subject_id": "agent_memory",
                                "subject_name": "Agent Memory",
                                "subject_type": "agent_memory",
                                "selection": {"selection_key": "daily-v1-422"},
                            },
                            "2_config_group": {
                                "config_group": "baseline_top50",
                                "primary_cutoff": 50,
                            },
                            "3_question_results_and_accuracy": {
                                "overall_accuracy": {
                                    "planned_questions": 422,
                                    "succeeded_questions": 422,
                                    "overall_mean_score_percent": 80.0,
                                    "binary_accuracy_percent": 80.0,
                                }
                            },
                            "4_question_token_usage_by_stage": {
                                "totals_by_stage": {
                                    "all_llm": {"total_tokens": 100},
                                    "all_embedding": {"total_tokens": 50},
                                }
                            },
                            "5_question_duration_by_stage": {},
                            "6_cache_hit_rate_stats": {
                                "llm_cache": {"hit_rate_percent": 10.0},
                                "embedding_cache": {"item_hit_rate_percent": 50.0},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                (d / "daily_eval_report.md").write_text("# report\n", encoding="utf-8")
                (d / "daily_eval_report.html").write_text("<html></html>\n", encoding="utf-8")

            trend = daily_runner.build_daily_trend(reports_root)
            self.assertEqual(
                [r["run_date"] for r in trend["rows"]],
                ["2026-11-20", "2026-12-02"],
            )
            self.assertEqual(
                [r["date_dir"] for r in trend["rows"]],
                ["2026-11-20_09-30-00", "2026-12-02_11-25-00"],
            )
            self.assertEqual(trend["date_count"], 2)

            # Same-day second timestamped batch must be deduplicated in trend (keep latest)
            # and `summary --date 2026-12-02` must auto-resolve the latest 2026-12-02_* directory.
            newer_same_day = reports_root / "2026-12-02_15-40-00" / "agent_memory__baseline_top50"
            newer_same_day.mkdir(parents=True, exist_ok=True)
            newer_payload = json.loads(
                (new_dir / "daily_eval_report.json").read_text(encoding="utf-8")
            )
            newer_payload["3_question_results_and_accuracy"]["overall_accuracy"][
                "overall_mean_score_percent"
            ] = 88.0
            (newer_same_day / "daily_eval_report.json").write_text(
                json.dumps(newer_payload), encoding="utf-8"
            )
            (newer_same_day / "daily_eval_report.md").write_text("# newer\n", encoding="utf-8")
            (newer_same_day / "daily_eval_report.html").write_text("<html></html>\n", encoding="utf-8")

            trend2 = daily_runner.build_daily_trend(reports_root)
            self.assertEqual(trend2["date_count"], 2)
            self.assertEqual(
                [r["date_dir"] for r in trend2["primary_rows"]],
                ["2026-11-20_09-30-00", "2026-12-02_15-40-00"],
            )
            self.assertEqual(
                [r["date_dir"] for r in trend2["archived_rows"]],
                ["2026-12-02_11-25-00"],
            )
            self.assertEqual(trend2["primary_rows"][-1]["overall_mean_score_percent"], 88.0)

            rc = daily_runner.main(
                ["summary", "--date", "2026-12-02", "--reports-root", str(reports_root)]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(
                (reports_root / "2026-12-02_15-40-00" / "daily-summary.json").is_file()
            )
            # Earlier same-day batch must NOT be treated as "previous day" baseline.
            import daily_summary

            prev = daily_summary._load_previous_complete_scores(
                reports_root, before_date="2026-12-02_15-40-00"
            )
            self.assertEqual(
                prev[("agent_memory", "baseline_top50", "daily-v1-422")], 80.0
            )

            prune_res = prune_reports_root(
                reports_root, keep_days=7, apply=False, as_of="2026-12-02_15-40-00"
            )
            self.assertEqual(prune_res["expired_dates"], ["2026-11-20_09-30-00"])
            self.assertEqual(
                prune_res["retained_dates"],
                ["2026-12-02_11-25-00", "2026-12-02_15-40-00"],
            )

    def test_daily_prune_skips_destroyed_ephemeral_backend_and_writes_0644_manifest(self) -> None:
        from daily_prune import prune_reports_root

        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            old_run = reports_root / "2026-11-01" / "agent_memory__baseline_top50"
            (old_run / "runtime" / "jobs").mkdir(parents=True, exist_ok=True)
            (old_run / "runtime" / "run_store.sqlite3").write_bytes(b"placeholder")
            (old_run / "daily_eval_report.json").write_text(
                json.dumps(
                    {
                        "1_test_subject": {"subject_id": "agent_memory"},
                        "2_config_group": {"config_group": "baseline_top50"},
                        "3_question_results_and_accuracy": {},
                        "4_question_token_usage_by_stage": {},
                        "5_question_duration_by_stage": {},
                        "6_cache_hit_rate_stats": {},
                    }
                ),
                encoding="utf-8",
            )
            (old_run / "daily_eval_report.md").write_text("# report\n", encoding="utf-8")
            (old_run / "daily_eval_report.html").write_text("<html></html>\n", encoding="utf-8")
            # Point run-spec to a dead port, but mark ephemeral_backend_destroyed=True.
            (old_run / "run-spec.json").write_text(
                json.dumps(
                    {
                        "ephemeral_backend_destroyed": True,
                        "endpoints": {
                            "redis_port": 1,
                            "es_url": "http://127.0.0.1:1",
                            "milvus_url": "http://127.0.0.1:1",
                        },
                    }
                ),
                encoding="utf-8",
            )
            res = prune_reports_root(reports_root, keep_days=7, apply=True, as_of="2026-12-02")
            self.assertEqual(res["expired_dates"], ["2026-11-01"])
            self.assertFalse((old_run / "runtime").exists())
            manifest_path = old_run / "pruned-manifest.json"
            self.assertTrue(manifest_path.is_file())
            mode = os.stat(manifest_path).st_mode & 0o777
            self.assertEqual(mode, 0o644)

    def test_daily_summary_omits_delta_vs_baseline_for_incomplete_time_boxed_run(self) -> None:
        import daily_summary

        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            date_dir = reports_root / "2026-12-02"
            for target_id, planned, succeeded, mean_score in (
                ("agent_memory__baseline_top50", 10, 10, 80.0),
                ("mem0__default", 10, 4, 90.0),
            ):
                tdir = date_dir / target_id
                tdir.mkdir(parents=True, exist_ok=True)
                (tdir / "daily_eval_report.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 4,
                            "1_test_subject": {
                                "subject_id": target_id.split("__")[0],
                                "subject_name": target_id,
                                "subject_type": "agent_memory"
                                if target_id.startswith("agent_memory")
                                else "competitor",
                                "completion_reason": "completed"
                                if succeeded == planned
                                else "time_boxed",
                                "selection": {"selection_key": "daily-v1-422"},
                            },
                            "2_config_group": {
                                "config_group": target_id.split("__")[1],
                                "primary_cutoff": 50,
                            },
                            "3_question_results_and_accuracy": {
                                "overall_accuracy": {
                                    "planned_questions": planned,
                                    "succeeded_questions": succeeded,
                                    "overall_mean_score_percent": mean_score,
                                    "binary_accuracy_percent": mean_score,
                                },
                                "by_dataset": {},
                                "by_family": {},
                            },
                            "4_question_token_usage_by_stage": {
                                "totals_by_stage": {
                                    "all_llm": {"total_tokens": 100},
                                    "all_embedding": {"total_tokens": 50},
                                }
                            },
                            "5_question_duration_by_stage": {},
                            "6_cache_hit_rate_stats": {
                                "llm_cache": {"hit_rate_percent": 10.0},
                                "embedding_cache": {"item_hit_rate_percent": 50.0},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
            summary = daily_summary.build_daily_summary(
                date_dir, run_date="2026-12-02"
            )
            group = summary["selection_groups"][0]
            by_target = {s["subject_id"]: s for s in group["1_overview"]}
            self.assertEqual(by_target["agent_memory"]["delta_vs_baseline_percent"], 0.0)
            self.assertIsNone(by_target["mem0"]["delta_vs_baseline_percent"])

    def test_daily_report_html_truncates_long_non_gold_context_while_preserving_gold_and_colors_scores(self) -> None:
        from daily_report import CutoffOutcome, _result_badge_html
        import daily_summary

        long_non_gold = "X" * 6000
        long_gold = "G" * 6000
        data = SubjectRunData(
            subject={
                "subject_id": "agent_memory",
                "subject_name": "Agent Memory",
                "subject_type": "agent_memory",
            },
            config_group={
                "name": "baseline_top50",
                "cutoffs": [50],
                "primary_cutoff": 50,
                "llm": {"model": "DeepSeek-V4.1-Flash-1017", "thinking_enabled": False},
                "embedding": {"model": "BAAI/bge-m3", "dimensions": 1024},
            },
            selection={"selection_key": "daily-v1-422", "selection_digest": "deadbeef"},
            run_id="run-html-1",
            run_date="2026-12-02",
            started_at="2026-12-02T00:00:00+08:00",
            finished_at="2026-12-02T01:00:00+08:00",
            total_wall_seconds=3600.0,
            cutoffs=(50,),
            primary_cutoff=50,
            histories=(HistoryInfo(history_id="h1", source_id="longmemeval", event_count=2),),
            questions=(
                QuestionInfo(
                    query_id="q1",
                    history_id="h1",
                    source_id="longmemeval",
                    canonical_family="single_fact_recall",
                    question="what?",
                    reference_answers=("G",),
                    answer_session_ids=("sess-gold",),
                    gold_events=({"kind": "session", "session_id": "sess-gold", "text": long_gold},),
                ),
                QuestionInfo(
                    query_id="q2",
                    history_id="h1",
                    source_id="beam",
                    canonical_family="summarization",
                    question="summary?",
                ),
            ),
            outcomes=(
                CutoffOutcome(
                    query_id="q1",
                    history_id="h1",
                    source_id="longmemeval",
                    top_k=50,
                    status="succeeded",
                    score=0.0,
                    passed=False,
                    model_answer="wrong",
                    retrieved_contexts=(
                        {"rank": 1, "content": long_non_gold, "session_id": "sess-other"},
                        {"rank": 2, "content": long_gold, "session_id": "sess-gold"},
                    ),
                ),
            ),
            events=(),
        )
        rep = build_daily_report(data)
        # Inject long retrieved contexts directly (simulating a full-content JSON report)
        # to verify HTML truncation of non-gold chunks while keeping gold chunks intact.
        q1_row = [r for r in rep["3_question_results_and_accuracy"]["questions"] if r["query_id"] == "q1"][0]
        q1_row["retrieved_contexts"] = [
            {"rank": 1, "content": long_non_gold, "is_gold": False},
            {"rank": 2, "content": long_gold, "is_gold": True},
        ]
        self.assertEqual(len(q1_row["retrieved_contexts"][0]["content"]), 6000)
        self.assertEqual(len(q1_row["retrieved_contexts"][1]["content"]), 6000)
        # HTML must truncate the non-gold context, preserve the gold context intact,
        # and render single-line col-err cells so missing rows don't stretch vertically.
        html = render_daily_report_html(rep)
        self.assertIn("已截断，原文共 6000 字符", html)
        self.assertIn(long_gold, html)
        self.assertNotIn(long_non_gold, html)
        self.assertIn('class="col-err v-col v-ov"', html)
        self.assertIn('class="err-clip"', html)
        self.assertNotIn("table.wide-table th{white-space:normal}", html)

        # Continuous-score & incomplete result badges must have clear semantic colors.
        self.assertIn("badge pass", _result_badge_html("1.000", score=1.0, status="succeeded"))
        self.assertIn("满分", _result_badge_html("1.000", score=1.0, status="succeeded"))
        self.assertIn("badge warn", _result_badge_html("0.250", score=0.25, status="succeeded"))
        self.assertIn("部分", _result_badge_html("0.250", score=0.25, status="succeeded"))
        self.assertIn("badge fail", _result_badge_html("0.000", score=0.0, status="succeeded"))
        self.assertIn("零分", _result_badge_html("0.000", score=0.0, status="succeeded"))
        self.assertIn("badge fail", _result_badge_html("-0.333", score=-0.333, status="succeeded"))
        self.assertIn("badge warn", _result_badge_html("未完成(missing)", status="missing"))
        self.assertIn("badge fail", _result_badge_html("未完成(failed)", status="failed"))
        # Daily summary diff table uses the same 3-tier coloring.
        self.assertIn("badge up", daily_summary._cell_result_with_diag_html({"result_label": "1.000", "score": 1.0, "status": "succeeded"}))
        self.assertIn("badge warn", daily_summary._cell_result_with_diag_html({"result_label": "0.600", "score": 0.6, "status": "succeeded"}))
        self.assertIn("badge down", daily_summary._cell_result_with_diag_html({"result_label": "0.000", "score": 0.0, "status": "succeeded"}))

    def test_cached_embedding_proxy_returns_400_on_malformed_json_and_bad_content_length(self) -> None:
        import urllib.error
        import urllib.request
        import response_transport

        with tempfile.TemporaryDirectory() as tmp:
            with response_transport.CachedEmbeddingProxy(
                upstream_base_url="http://127.0.0.1:11434/v1",
                expected_model="bge-m3",
                event_log_path=Path(tmp) / "proxy.jsonl",
                scope_provider=lambda: {},
                cache_mode_value="read-write",
            ) as proxy:
                base_url = proxy.base_url
                req = urllib.request.Request(
                    f"{base_url}/embeddings",
                    data=b"{bad json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()

                req2 = urllib.request.Request(
                    f"{base_url}/embeddings",
                    data=json.dumps({"model": "bge-m3"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req2, timeout=5)
                self.assertEqual(ctx2.exception.code, 400)
                ctx2.exception.close()

    def test_sigterm_keyboard_interrupt_still_writes_summary_and_ephemeral_destroyed(self) -> None:
        from unittest import mock
        from contextlib import contextmanager

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reports_root = tmp_path / "reports"
            suite = suite_config.load_suite_config(
                MINI8_DIR / "daily_suite.yml",
                env={"MINI8_SAMPLING_CONFIG": str(MINI8_DIR / "sampling.yml")},
            )
            created_out_dirs: list[Path] = []

            @contextmanager
            def fake_ephemeral(run_dir, *, target_id, keep_data=False):
                class _EP:
                    def env_overrides(self):
                        return {"MINI8_BACKEND_MODE": "external"}
                yield _EP()

            def fake_exec(cmd, cwd, env):
                cmd_list = list(cmd)
                if "prepare" in cmd_list:
                    out_dir = Path(cmd_list[cmd_list.index("prepare") + 1])
                    created_out_dirs.append(out_dir)
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / "run-spec.json").write_text(
                        json.dumps({"run_date": "2026-12-02"}), encoding="utf-8"
                    )
                    return 0
                if "run" in cmd_list:
                    raise KeyboardInterrupt("simulated SIGTERM")
                return 0

            with mock.patch.dict(os.environ, {"MINI8_BACKEND_MODE": "ephemeral-docker"}, clear=False):
                with mock.patch.object(daily_runner, "ephemeral_backend", side_effect=fake_ephemeral):
                    code, summary = daily_runner.run_daily_suite(
                        suite,
                        run_date="2026-12-02_16-30-00",
                        reports_root=reports_root,
                        target_ids=("agent_memory__baseline_top50",),
                        executor=fake_exec,
                    )
            self.assertEqual(code, 3)
            self.assertTrue(summary["time_boxed"])
            self.assertTrue(Path(summary["summary"]["json_path"]).is_file())
            self.assertTrue(Path(summary["index"]["json_path"]).is_file())
            self.assertTrue(Path(summary["trend"]["json_path"]).is_file())
            self.assertEqual(len(created_out_dirs), 1)
            spec = json.loads((created_out_dirs[0] / "run-spec.json").read_text(encoding="utf-8"))
            self.assertTrue(spec.get("ephemeral_backend_destroyed"))

    def test_corrupt_canonical_query_result_is_failed_even_when_outcome_json_says_succeeded(self) -> None:
        import hashlib
        from daily_report import collect_agent_memory_run

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "agent_memory__baseline_top50"
            canon = run_dir / "artifacts" / "canonical"
            (canon / "histories").mkdir(parents=True)
            (canon / "queries").mkdir(parents=True)
            (canon / "query-results").mkdir(parents=True)
            (run_dir / "run-spec.json").write_text(
                json.dumps(
                    {
                        "run_date": "2026-12-02_16-50-00",
                        "subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "subject_type": "agent_memory",
                        },
                        "config_group": {"name": "baseline_top50", "cutoffs": [50], "primary_cutoff": 50},
                    }
                ),
                encoding="utf-8",
            )
            (canon / "histories" / "h1.json").write_text(
                json.dumps(
                    {
                        "source_id": "longmemeval",
                        "history": {
                            "history_id": "h1",
                            "events": [
                                {
                                    "event_id": "e1",
                                    "session_id": "s1",
                                    "role": "user",
                                    "content": "hello",
                                    "timestamp": "2026-01-01",
                                }
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )
            qid = "lme-q-corrupt-1"
            (canon / "queries" / "q1.json").write_text(
                json.dumps(
                    {
                        "source_id": "longmemeval",
                        "query": {
                            "query_id": qid,
                            "history_id": "h1",
                            "question": "q?",
                            "canonical_family": "single_fact_recall",
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Write corrupt query-result using the EXACT 64-char CanonicalLauncher hash stem.
            canonical_stem = hashlib.sha256(
                json.dumps(
                    {"query_id": qid, "schema_version": 1},
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            (canon / "query-results" / f"{canonical_stem}.json").write_text(
                "{truncated-json", encoding="utf-8"
            )
            # Also create a worker outcome.json falsely reporting succeeded.
            job_dir = run_dir / "canonical-worker" / "query_eval" / "job-1"
            job_dir.mkdir(parents=True)
            (job_dir / "outcome.json").write_text(
                json.dumps({"status": "succeeded"}), encoding="utf-8"
            )
            (run_dir / "runtime" / "jobs").mkdir(parents=True)
            (run_dir / "runtime" / "jobs" / "job-1.json").write_text(
                json.dumps(
                    {
                        "job": {
                            "job_id": "job-1",
                            "kind": "query_eval",
                            "history_id": "h1",
                            "query_id": qid,
                            "status": "succeeded",
                            "updated_at": "2026-12-02T16:50:00+08:00",
                        }
                    }
                ),
                encoding="utf-8",
            )
            data = collect_agent_memory_run(run_dir)
            self.assertEqual(data.run_date, "2026-12-02")
            self.assertEqual(len(data.outcomes), 1)
            self.assertEqual(data.outcomes[0].status, "failed")
            self.assertIn("corrupt_artifact:", data.outcomes[0].error or "")


if __name__ == "__main__":
    unittest.main()
