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
                                    "planned_questions": 1,
                                    "succeeded_questions": 1,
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
                ["2026-11-20_09-30-00", "2026-12-02_11-25-00"],
            )
            prune_res = prune_reports_root(
                reports_root, keep_days=7, apply=False, as_of="2026-12-02_11-25-00"
            )
            self.assertEqual(prune_res["expired_dates"], ["2026-11-20_09-30-00"])
            self.assertEqual(prune_res["retained_dates"], ["2026-12-02_11-25-00"])


if __name__ == "__main__":
    unittest.main()
