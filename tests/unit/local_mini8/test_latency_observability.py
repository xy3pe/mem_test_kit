"""Unit tests for Phase 49: comparable latency observability, async write profiling, and anti-jitter gates."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_diff import diff_runs, render_daily_diff_html, render_daily_diff_markdown  # noqa: E402
from daily_report import (  # noqa: E402
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    TelemetryEvent,
    build_daily_report,
    collect_agent_memory_run,
    render_daily_report_html,
    render_daily_report_markdown,
)
from daily_runner import build_daily_trend, write_daily_trend  # noqa: E402
from daily_summary import build_daily_summary, render_daily_summary_html  # noqa: E402
from daily_trend_html import render_daily_trend_html  # noqa: E402
from latency_stats import (  # noqa: E402
    classify_write_history,
    compute_distribution,
    evaluate_latency_gate,
    history_length_bucket,
)
from report_theme import render_delta_bar_html  # noqa: E402
from response_transport import LocalTransport, TransportFailure  # noqa: E402


class LatencyStatsUnitTests(unittest.TestCase):
    def test_distribution_percentiles_and_sanitization(self) -> None:
        dist = compute_distribution([10.0, 20.0, 30.0, 40.0, 100.0, float("nan"), True, None], digits=2)
        self.assertEqual(dist["count"], 5)
        self.assertEqual(dist["p50"], 30.0)
        self.assertGreaterEqual(dist["p95"], dist["p90"])
        self.assertGreaterEqual(dist["p99"], dist["p95"])
        self.assertEqual(dist["max"], 100.0)

        empty = compute_distribution([float("inf"), False])
        self.assertEqual(empty["count"], 0)
        self.assertIsNone(empty["p95"])

    def test_sync_vs_async_write_classification_and_drain(self) -> None:
        # Sync write: foreground ack ~= history wall time
        sync_prof = classify_write_history(
            history_wall_ms=1520.0,
            turn_ack_ms=[600.0, 450.0, 450.0],
            event_count=3,
            write_granularity="turn",
        )
        self.assertEqual(sync_prof["write_mode"], "sync")
        self.assertEqual(sync_prof["first_turn_ack_ms"], 600.0)
        self.assertEqual(sync_prof["steady_turn_ack_ms"], [450.0, 450.0])
        self.assertAlmostEqual(sync_prof["effective_turn_ms"], 1520.0 / 3.0, places=2)

        # Async write (e.g. queued infer=true extraction): fast ack (20ms), long background drain (12s)
        async_prof = classify_write_history(
            history_wall_ms=12060.0,
            turn_ack_ms=[20.0, 20.0, 20.0],
            turn_ready_ms=[4000.0, 3900.0, 4100.0],
            deferred_build_wall_ms=3000.0,
            has_queued_state=True,
            event_count=3,
            write_granularity="turn",
        )
        self.assertEqual(async_prof["write_mode"], "async")
        self.assertEqual(async_prof["sum_ack_ms"], 60.0)
        self.assertEqual(async_prof["async_drain_ms"], 12000.0)
        self.assertAlmostEqual(async_prof["effective_turn_ms"], 4020.0, places=1)
        self.assertEqual(async_prof["turn_ready_ms"], [4000.0, 3900.0, 4100.0])

        self.assertEqual(history_length_bucket(20)[0], "short_lt50")
        self.assertEqual(history_length_bucket(120)[0], "medium_50_199")
        self.assertEqual(history_length_bucket(300)[0], "long_ge200")

    def test_anti_jitter_latency_gate_guards(self) -> None:
        # Low sample count -> skipped, never fires
        low_n = evaluate_latency_gate(
            rule_name="max_retrieval_p95_increase_pct",
            label="检索 P95",
            base_ms=200.0,
            head_ms=600.0,
            sample_count=10,
            max_increase_pct=25.0,
        )
        self.assertFalse(low_n["triggered"])
        self.assertIn("insufficient_samples", low_n["skipped_reason"])

        # Small absolute delta (+5ms = +50%, below 50ms noise floor) -> does NOT fire
        tiny_delta = evaluate_latency_gate(
            rule_name="max_retrieval_p95_increase_pct",
            label="检索 P95",
            base_ms=10.0,
            head_ms=15.0,
            sample_count=50,
            max_increase_pct=25.0,
        )
        self.assertFalse(tiny_delta["triggered"])

        # Real regression (+100%, +200ms, n=50) -> fires cleanly
        real_reg = evaluate_latency_gate(
            rule_name="max_retrieval_p95_increase_pct",
            label="检索 P95",
            base_ms=200.0,
            head_ms=400.0,
            sample_count=50,
            max_increase_pct=25.0,
        )
        self.assertTrue(real_reg["triggered"])
        self.assertIn("+100.00%", real_reg["message"])

        # Reversed delta bar semantics for latency: faster (-12%) = green pass, slower (+18%) = red fail
        faster_html = render_delta_bar_html(-12.0, lower_is_better=True, unit="%", digits=1)
        slower_html = render_delta_bar_html(18.0, lower_is_better=True, unit="%", digits=1)
        self.assertIn("badge pass", faster_html)
        self.assertIn("var(--pass-bar)", faster_html)
        self.assertIn("badge fail", slower_html)
        self.assertIn("var(--fail-bar)", slower_html)


class TransportAndPipelineLatencyTests(unittest.TestCase):
    def test_local_transport_records_admission_wait_and_upstream_http_ms(self) -> None:
        class _FakeResp:
            status_code = 200
            body = b'{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}'
            headers = {"Content-Type": "application/json"}

            def header(self, name: str, default: str = "") -> str:
                return self.headers.get(name, default)

            def json(self):
                return json.loads(self.body.decode("utf-8"))

        class _SlowUpstream:
            def post_json(self, url, *, headers, payload, timeout):
                time.sleep(0.015)
                return _FakeResp()

        def _slow_slot(*, deadline=None):
            time.sleep(0.015)
            return "sk-test", "slot-1"

        with tempfile.TemporaryDirectory() as tmp:
            ev_log = Path(tmp) / "cache-events.jsonl"
            transport = LocalTransport(
                upstream=_SlowUpstream(),
                event_log_path=ev_log,
                llm_cache_mode="bypass",
            )
            with patch("response_transport.acquire_llm_key_slot", side_effect=_slow_slot):
                transport.post_json(
                    "http://example.invalid/v1/chat/completions",
                    headers={"X-Mem2-Stage": "answer", "Content-Type": "application/json"},
                    payload={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
                    timeout=5.0,
                )
            rows = [json.loads(line) for line in ev_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertGreaterEqual(row["admission_wait_ms"], 10.0)
            self.assertGreaterEqual(row["upstream_http_ms"], 10.0)
            self.assertGreaterEqual(row["wall_ms"], row["admission_wait_ms"] + row["upstream_http_ms"] - 2.0)

            # Admission timeout exception must still record admission_wait_ms via try..finally
            def _timeout_slot(*, deadline=None):
                time.sleep(0.015)
                raise TransportFailure("Shared upstream admission timed out")

            with patch("response_transport.acquire_llm_key_slot", side_effect=_timeout_slot):
                with self.assertRaises(TransportFailure):
                    transport.post_json(
                        "http://example.invalid/v1/chat/completions",
                        headers={"X-Mem2-Stage": "answer", "Content-Type": "application/json"},
                        payload={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
                        timeout=5.0,
                    )
            rows = [json.loads(line) for line in ev_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 2)
            self.assertGreaterEqual(rows[1]["admission_wait_ms"], 10.0)
            self.assertEqual(rows[1]["upstream_http_ms"], 0.0)

    def test_end_to_end_latency_profile_async_write_diff_gate_fallback_and_trend_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def _make_run_report(
                run_date: str,
                commit: str,
                *,
                ret_local_ms: float,
                ret_cache_hit: bool,
                async_write: bool,
                n_questions: int = 24,
            ) -> dict:
                histories = (
                    HistoryInfo(
                        history_id="h1",
                        source_id="longmemeval",
                        event_count=60,
                        build_seconds=12.0 if async_write else 3.0,
                        status="succeeded",
                        turn_ack_ms=tuple([20.0] * 60) if async_write else tuple([50.0] * 60),
                        turn_ready_ms=tuple([200.0] * 60) if async_write else (),
                        deferred_build_wall_ms=4000.0 if async_write else None,
                        has_queued_state=async_write,
                        write_granularity="turn",
                    ),
                )
                questions = tuple(
                    QuestionInfo(
                        query_id=f"q{i}",
                        source_id="longmemeval",
                        history_id="h1",
                        canonical_family="single_fact_recall",
                        raw_family="single",
                        question=f"Question {i}?",
                        reference_answers=("Shanghai",),
                    )
                    for i in range(n_questions)
                )
                ret_transport_ms = 5.0 if ret_cache_hit else 120.0
                ret_adm_ms = 0.0 if ret_cache_hit else 40.0
                outcomes = []
                events = []
                for i in range(n_questions):
                    qid = f"q{i}"
                    ret_total_ms = ret_local_ms + ret_transport_ms + ret_adm_ms
                    outcomes.append(
                        CutoffOutcome(
                            query_id=qid,
                            source_id="longmemeval",
                            history_id="h1",
                            top_k=50,
                            status="succeeded",
                            metric_name="longmemeval_judge_pass_rate",
                            score=1.0,
                            passed=True,
                            actual_k=10,
                            model_answer="Shanghai",
                            judge_rationale="ok",
                            retrieval_seconds=ret_total_ms / 1000.0,
                            answer_seconds=1.5,
                            judge_seconds=4.0,  # Must be excluded from user_e2e!
                        )
                    )
                    events.append(
                        TelemetryEvent(
                            stage="embedding",
                            phase="retrieval",
                            source_id="longmemeval",
                            history_id="h1",
                            query_id=qid,
                            raw={
                                "stage": "embedding",
                                "upstream": 0 if ret_cache_hit else 1,
                                "lookups": 1,
                                "hits": 1 if ret_cache_hit else 0,
                                "misses": 0 if ret_cache_hit else 1,
                                "status": 200,
                                "wall_ms": ret_transport_ms + ret_adm_ms,
                                "upstream_http_ms": 0.0 if ret_cache_hit else ret_transport_ms,
                                "admission_wait_ms": ret_adm_ms,
                            },
                        )
                    )
                    events.append(
                        TelemetryEvent(
                            stage="answer",
                            phase="answer",
                            source_id="longmemeval",
                            history_id="h1",
                            query_id=qid,
                            top_k=50,
                            raw={
                                "stage": "answer",
                                "upstream": 1,
                                "lookups": 1,
                                "hits": 0,
                                "misses": 1,
                                "status": 200,
                                "wall_ms": 1500.0,
                                "upstream_http_ms": 1200.0,
                                "admission_wait_ms": 300.0,
                                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
                            },
                        )
                    )
                run_data = SubjectRunData(
                    subject={
                        "subject_id": "agent_memory",
                        "subject_name": "Agent Memory",
                        "subject_type": "agent_memory",
                        "repository": "https://example.invalid/repo",
                        "commit": commit,
                        "kit_commit": "81ae8ac",
                    },
                    config_group={
                        "name": "baseline_top50",
                        "description": "Baseline",
                        "method_fingerprint": "fp-1",
                        "deployment_id": "dep-1",
                        "cutoffs": [50],
                        "primary_cutoff": 50,
                        "workers": 8,
                        "llm": {"model": "demo", "endpoint": "http://invalid", "max_tokens": 1024, "thinking_enabled": False},
                        "embedding": {"model": "bge-m3", "dimensions": 1024, "digest": "d1"},
                        "system_params": {"infer": True},
                        "cache_policy": {"llm_cache_mode": "read-write", "embedding_cache_mode": "read-write"},
                    },
                    selection={"selection_key": "daily-422", "selection_digest": "sel-1"},
                    run_id=f"run-{run_date}",
                    run_date=run_date,
                    started_at=f"{run_date}T02:00:00+08:00",
                    finished_at=f"{run_date}T02:02:00+08:00",
                    total_wall_seconds=120.0,
                    cutoffs=(50,),
                    primary_cutoff=50,
                    histories=histories,
                    questions=questions,
                    outcomes=tuple(outcomes),
                    events=tuple(events),
                )
                return build_daily_report(run_data)

            base_dir = root / "2026-12-02" / "agent_memory__baseline_top50"
            head_dir = root / "2026-12-03" / "agent_memory__baseline_top50"
            base_dir.mkdir(parents=True)
            head_dir.mkdir(parents=True)

            # Base: warm cache, local retrieval 100ms, sync write
            base_doc = _make_run_report("2026-12-02", "aaaa1111", ret_local_ms=100.0, ret_cache_hit=True, async_write=False)
            # Head: cold cache, local retrieval 260ms (+160% local regression!), async write
            head_doc = _make_run_report("2026-12-03", "bbbb2222", ret_local_ms=260.0, ret_cache_hit=False, async_write=True)

            (base_dir / "daily_eval_report.json").write_text(json.dumps(base_doc), encoding="utf-8")
            (head_dir / "daily_eval_report.json").write_text(json.dumps(head_doc), encoding="utf-8")

            # Verify Section 5 latency_profile on Head (async write + cold retrieval + user_e2e excluding judge)
            head_s5 = head_doc["5_question_duration_by_stage"]
            lp = head_s5["latency_profile"]
            self.assertEqual(lp["write"]["write_mode"], "async")
            self.assertAlmostEqual(lp["write"]["add_ack_ms"]["p50"], 20.0, places=1)
            self.assertAlmostEqual(lp["write"]["weighted_effective_turn_ms"], 200.0, places=1)
            self.assertGreater(lp["write"]["async_drain_ms"]["total"], 10000.0)
            self.assertAlmostEqual(lp["retrieval"]["local_engine_ms"]["p95"], 260.0, places=1)
            self.assertEqual(lp["retrieval"]["cold_count"], 24)
            self.assertEqual(lp["retrieval"]["cold_ratio_percent"], 100.0)
            # user_e2e = retrieval (0.42s) + answer (1.5s) = 1.92s, NOT including judge (4.0s)!
            self.assertAlmostEqual(lp["user_e2e"]["all_seconds"]["p50"], 1.92, places=2)
            # net user_e2e removes ret_adm (0.04s) + ans_adm (0.30s) = 1.58s
            self.assertAlmostEqual(lp["user_e2e"]["net_seconds"]["p50"], 1.58, places=2)
            self.assertIn("p95", head_s5["summary"]["by_stage_seconds"]["retrieval"])
            self.assertIn("p99", head_s5["summary"]["by_stage_seconds"]["retrieval"])

            # Verify MD + HTML render cleanly with async/cold-warm/breakdown info
            rep_md = render_daily_report_markdown(head_doc)
            rep_html = render_daily_report_html(head_doc)
            self.assertIn("异步抽取", rep_md)
            self.assertIn("用户侧 E2E", rep_md)
            self.assertIn("检索阶段耗时构成", rep_html)
            self.assertIn("写入端到端就绪均摊", rep_html)

            # Verify daily_summary surfaces fair write/retrieval/E2E columns
            sum_doc = build_daily_summary(root / "2026-12-03")
            sum_html = render_daily_summary_html(sum_doc)
            self.assertIn("写入 P50/P95", sum_html)
            self.assertIn("本地", sum_html)
            self.assertIn("用户 E2E", sum_html)

            # Verify daily_diff detects warm-vs-cold mismatch, falls back to local_engine_ms, and fires gate!
            diff_doc = diff_runs(
                base_dir,
                head_dir,
                max_retrieval_p95_increase_pct=30.0,
                max_add_turn_p95_increase_pct=50.0,
            )
            lat_cmp = diff_doc["latency_comparison"]
            self.assertEqual(lat_cmp["retrieval_gate_basis"], "paired_local_engine_ms")
            self.assertEqual(lat_cmp["write"]["gate_basis"], "per_turn_add_ready_ms")
            self.assertTrue(lat_cmp["retrieval_gate"]["triggered"])
            self.assertTrue(lat_cmp["write"]["gate"]["triggered"])
            self.assertFalse(diff_doc["regression_gate"]["passed"])
            rule_names = {r["rule"] for r in diff_doc["regression_gate"]["triggered_rules"]}
            self.assertIn("max_retrieval_p95_increase_pct", rule_names)
            self.assertIn("max_add_turn_p95_increase_pct", rule_names)

            # Verify 1-history async run WITHOUT per-turn ready_ms does NOT bypass n>=20 via event_count!
            head_no_ready = json.loads(json.dumps(head_doc))
            head_no_ready["5_question_duration_by_stage"]["latency_profile"]["write"]["add_ready_ms"] = compute_distribution([])
            head_no_ready_dir = root / "2026-12-03-noready" / "agent_memory__baseline_top50"
            head_no_ready_dir.mkdir(parents=True)
            (head_no_ready_dir / "daily_eval_report.json").write_text(json.dumps(head_no_ready), encoding="utf-8")
            diff_no_ready = diff_runs(
                base_dir,
                head_no_ready_dir,
                max_add_turn_p95_increase_pct=10.0,
            )
            w_gate_nr = diff_no_ready["latency_comparison"]["write"]["gate"]
            self.assertEqual(diff_no_ready["latency_comparison"]["write"]["gate_basis"], "per_history_effective_turn_ms")
            self.assertFalse(w_gate_nr["triggered"])
            self.assertEqual(w_gate_nr["sample_count"], 1)
            self.assertIn("insufficient_samples", w_gate_nr["skipped_reason"])

            diff_md = render_daily_diff_markdown(diff_doc)
            diff_html = render_daily_diff_html(diff_doc)
            self.assertIn("配对时延对比", diff_md)
            self.assertIn("配对时延对比", diff_html)
            self.assertIn("badge fail", diff_html)

            # Verify daily_trend extracts latency fields, writes daily-trend.md columns, and renders metric tabs
            trend_paths = write_daily_trend(root)
            trend_md = Path(trend_paths["markdown_path"]).read_text(encoding="utf-8")
            self.assertIn("检索 P50/P95 (ms)", trend_md)
            self.assertIn("写入 P50 (ms/turn)", trend_md)
            trend_doc = build_daily_trend(root)
            head_trend_row = [r for r in trend_doc["primary_rows"] if r["run_date"] == "2026-12-03"][0]
            self.assertAlmostEqual(head_trend_row["add_turn_p50_ms"], 20.0, places=1)
            self.assertAlmostEqual(head_trend_row["retrieval_local_p95_ms"], 260.0, places=1)
            self.assertAlmostEqual(head_trend_row["user_e2e_p50_s"], 1.58, places=2)
            trend_html = render_daily_trend_html(trend_doc)
            self.assertIn('id="metric-tabs"', trend_html)
            self.assertIn('data-metric="retrieval_local_p95"', trend_html)
            self.assertIn('data-metric="add_turn_p50"', trend_html)
            self.assertIn('data-metric="add_effective_turn"', trend_html)
            self.assertIn('data-metric="user_e2e_p50"', trend_html)

    def test_missing_retrieval_telemetry_stays_unknown_and_multi_attempt_and_reused_histories_isolated(self) -> None:
        # 1) Missing retrieval telemetry MUST NOT fabricate local_only or retrieval_local_ms
        no_tel_report = build_daily_report(
            SubjectRunData(
                subject={"subject_id": "comp", "subject_name": "Comp", "subject_type": "competitor", "repository": "", "commit": "a", "kit_commit": "b"},
                config_group={"name": "default", "description": "", "method_fingerprint": "", "deployment_id": "", "cutoffs": [50], "primary_cutoff": 50, "workers": 1, "llm": {}, "embedding": {}, "system_params": {}, "cache_policy": {}},
                selection={"selection_key": "s", "selection_digest": "d"},
                run_id="r1",
                run_date="2026-12-03",
                started_at="2026-12-03T00:00:00+08:00",
                finished_at="2026-12-03T00:01:00+08:00",
                total_wall_seconds=60.0,
                cutoffs=(50,),
                primary_cutoff=50,
                histories=(HistoryInfo("h1", "longmemeval", 5, 1.0, "succeeded", write_reused=True),),
                questions=(QuestionInfo("q1", "longmemeval", "h1", "single_fact_recall", "s", "Q?", ("A",)),),
                outcomes=(CutoffOutcome("q1", "longmemeval", "h1", 50, "succeeded", "m", 1.0, True, 1, "A", "ok", retrieval_seconds=0.8, answer_seconds=1.2, judge_seconds=0.5),),
                events=(),
            )
        )
        s5 = no_tel_report["5_question_duration_by_stage"]
        self.assertEqual(s5["questions"][0]["retrieval_cache_state"], "unknown")
        self.assertIsNone(s5["questions"][0]["retrieval_local_ms"])
        self.assertEqual(s5["latency_profile"]["retrieval"]["local_engine_ms"]["count"], 0)
        self.assertEqual(s5["latency_profile"]["write"]["reused_histories_count"], 1)
        self.assertEqual(s5["latency_profile"]["write"]["histories_count"], 0)

        # 2) collect_agent_memory_run: failed attempt1 + succeeded attempt2 + reused history h2
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a1 = root / "attempt1"
            a2 = root / "attempt2"
            for d in (a1, a2):
                (d / "artifacts/canonical/histories").mkdir(parents=True)
                (d / "artifacts/canonical/queries").mkdir(parents=True)
                (d / "runtime/jobs").mkdir(parents=True)
            hist_payload = {
                "source_id": "longmemeval",
                "history": {"history_id": "h1", "events": [{"event_id": f"e{i}", "content": "hi"} for i in range(4)]},
            }
            reused_payload = {
                "source_id": "longmemeval",
                "history": {"history_id": "h2", "events": [{"event_id": f"r{i}", "content": "hi"} for i in range(10)]},
            }
            for d in (a1, a2):
                (d / "artifacts/canonical/histories/h1.json").write_text(json.dumps(hist_payload), encoding="utf-8")
                (d / "artifacts/canonical/histories/h2.json").write_text(json.dumps(reused_payload), encoding="utf-8")
                (d / "artifacts/canonical/queries/q1.json").write_text(
                    json.dumps({"source_id": "longmemeval", "query": {"query_id": "q1", "history_id": "h1", "question": "Q?", "reference_answers": ["A"]}}),
                    encoding="utf-8",
                )
            # Attempt 1: h1 failed mid-way with 2 history-events.jsonl lines
            j1_dir = a1 / "canonical-worker/history_build/job-h1-a1"
            j1_dir.mkdir(parents=True)
            (j1_dir / "history-events.jsonl").write_text(
                "\n".join(json.dumps({"state": "written", "wall_ms": 500.0}) for _ in range(2)) + "\n",
                encoding="utf-8",
            )
            (a1 / "runtime/jobs/job-h1-a1.json").write_text(
                json.dumps({"job": {"job_id": "job-h1-a1", "kind": "history_build", "history_id": "h1", "status": "failed", "updated_at": "2026-12-03T01:00:00+08:00"}}),
                encoding="utf-8",
            )
            # Attempt 2: h1 succeeded cleanly with 4 history-events.jsonl lines; h2 reused (wall_ms=None)
            j2_dir = a2 / "canonical-worker/history_build/job-h1-a2"
            j2_dir.mkdir(parents=True)
            (j2_dir / "history-events.jsonl").write_text(
                "\n".join(json.dumps({"state": "written", "wall_ms": 100.0}) for _ in range(4)) + "\n",
                encoding="utf-8",
            )
            (a2 / "runtime/jobs/job-h1-a2.json").write_text(
                json.dumps({"job": {"job_id": "job-h1-a2", "kind": "history_build", "history_id": "h1", "status": "succeeded", "updated_at": "2026-12-03T01:05:00+08:00"}}),
                encoding="utf-8",
            )
            j_reused = a2 / "canonical-worker/history_build/job-h2-reused"
            j_reused.mkdir(parents=True)
            (j_reused / "add_metrics.json").write_text(
                json.dumps({"history_id": "h2", "source_id": "longmemeval", "status": "reused", "wall_ms": None, "turns": []}),
                encoding="utf-8",
            )
            (a2 / "runtime/jobs/job-h2-reused.json").write_text(
                json.dumps({"job": {"job_id": "job-h2-reused", "kind": "history_build", "history_id": "h2", "status": "succeeded", "updated_at": "2026-12-03T01:05:01+08:00"}}),
                encoding="utf-8",
            )
            data = collect_agent_memory_run(a1, include=(a2,))
            by_h = {h.history_id: h for h in data.histories}
            # h1 MUST take ONLY succeeded attempt2 (4 turns x 100ms = 0.4s, sync), NOT attempt1+attempt2!
            self.assertEqual(len(by_h["h1"].turn_ack_ms), 4)
            self.assertAlmostEqual(by_h["h1"].build_seconds, 0.4, places=3)
            self.assertFalse(by_h["h1"].write_reused)
            # h2 MUST be flagged reused with build_seconds=None so it never distorts latency stats
            self.assertTrue(by_h["h2"].write_reused)
            self.assertIsNone(by_h["h2"].build_seconds)
            rep = build_daily_report(data)
            lw = rep["5_question_duration_by_stage"]["latency_profile"]["write"]
            self.assertEqual(lw["write_mode"], "sync")
            self.assertEqual(lw["histories_count"], 1)
            self.assertEqual(lw["reused_histories_count"], 1)
            self.assertAlmostEqual(lw["add_ack_ms"]["p50"], 100.0, places=1)

    def test_unified_workbench_pagination_sorting_and_top10_hotspots(self) -> None:
        n = 60
        questions = tuple(
            QuestionInfo(
                query_id=f"wq-{i:03d}",
                source_id="longmemeval",
                history_id="h1",
                canonical_family="single_fact_recall",
                raw_family="single",
                question=f"Workbench question {i}?",
                reference_answers=("Shanghai",),
            )
            for i in range(n)
        )
        outcomes = tuple(
            CutoffOutcome(
                query_id=f"wq-{i:03d}",
                source_id="longmemeval",
                history_id="h1",
                top_k=50,
                status="succeeded",
                metric_name="longmemeval_judge_pass_rate",
                score=0.0 if i == 0 else 1.0,
                passed=i != 0,
                actual_k=10,
                model_answer="Beijing" if i == 0 else "Shanghai",
                judge_rationale="wrong" if i == 0 else "ok",
                retrieval_seconds=(100.0 + i * 20.0) / 1000.0,
                answer_seconds=1.0,
                judge_seconds=0.5,
            )
            for i in range(n)
        )
        events = tuple(
            TelemetryEvent(
                stage="answer",
                phase="answer",
                source_id="longmemeval",
                history_id="h1",
                query_id=f"wq-{i:03d}",
                top_k=50,
                raw=(
                    {
                        "stage": "answer",
                        "upstream": 0,
                        "lookups": 1,
                        "hits": 1,
                        "misses": 0,
                        "status": 200,
                        "wall_ms": 5.0,
                        "cached_usage": {
                            "prompt_tokens": 9000,
                            "completion_tokens": 999,
                            "total_tokens": 9999,
                        },
                    }
                    if i == 58
                    else {
                        "stage": "answer",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "misses": 1,
                        "status": 200,
                        "wall_ms": 1000.0,
                        "usage": {
                            "prompt_tokens": 100 + i * 10,
                            "completion_tokens": 20,
                            "total_tokens": 120 + i * 10,
                        },
                    }
                ),
            )
            for i in range(n)
        )
        rep = build_daily_report(
            SubjectRunData(
                subject={"subject_id": "agent_memory", "subject_name": "Agent Memory", "subject_type": "agent_memory", "repository": "", "commit": "abc123", "kit_commit": "def456"},
                config_group={"name": "baseline_top50", "description": "", "method_fingerprint": "fp", "deployment_id": "dep", "cutoffs": [50], "primary_cutoff": 50, "workers": 4, "llm": {}, "embedding": {}, "system_params": {}, "cache_policy": {}},
                selection={"selection_key": "daily-422", "selection_digest": "sel"},
                run_id="wb-1",
                run_date="2026-12-03",
                started_at="2026-12-03T00:00:00+08:00",
                finished_at="2026-12-03T00:05:00+08:00",
                total_wall_seconds=300.0,
                cutoffs=(50,),
                primary_cutoff=50,
                histories=(HistoryInfo("h1", "longmemeval", 50, 5.0, "succeeded", turn_ack_ms=(100.0,) * 50),),
                questions=questions,
                outcomes=outcomes,
                events=events,
            )
        )
        # JSON keeps all 60 items in sections 3, 4, 5 untouched, with logical tokens populated
        self.assertEqual(len(rep["3_question_results_and_accuracy"]["questions"]), n)
        self.assertEqual(len(rep["4_question_token_usage_by_stage"]["questions"]), n)
        self.assertEqual(len(rep["5_question_duration_by_stage"]["questions"]), n)
        tok_58 = next(
            r for r in rep["4_question_token_usage_by_stage"]["questions"] if r["query_id"] == "wq-058"
        )
        self.assertEqual(tok_58["query_llm_total_tokens"], 0)
        self.assertEqual(tok_58["query_llm_logical_total_tokens"], 9999)

        html = render_daily_report_html(rep)
        md = render_daily_report_markdown(rep)
        # Unified workbench controls & per-question perf strip for BOTH failed and passed rows
        self.assertIn('id="q-sort"', html)
        self.assertIn('value="tok_logical_desc"', html)
        self.assertIn('value="tok_desc"', html)
        self.assertIn('id="q-pager"', html)
        self.assertIn('id="q-page-size"', html)
        self.assertIn('data-filter-mode="slow"', html)
        self.assertEqual(html.count('class="q-perf-strip"'), n)
        # Section 4 and 5 render Top 10 hotspots ONLY (10 each = 20 hotspot links), NOT 60+60 duplicate rows
        self.assertIn("Top 10 最高 Token 消耗题目", html)
        self.assertIn("Top 10 最慢检索题目", html)
        self.assertIn('data-jump-sort="tok_logical_desc"', html)
        self.assertIn('data-jump-sort="ret_desc"', html)
        self.assertEqual(html.count('class="hotspot-qid"'), 20)
        self.assertIn("Top 10 最高 Token 消耗题目", md)
        self.assertIn("Top 10 最慢检索题目", md)
        # Fully-cached heavy item wq-058 (actual=0, logical=9999) MUST appear consistently in Section 3 & Section 4 Top-10!
        s3_part = html.split('<section id="s3">', 1)[1].split('<section id="s4">', 1)[0]
        s4_part = html.split('<section id="s4">', 1)[1].split('<section id="s5">', 1)[0]
        s5_part = html.split('<section id="s5">', 1)[1].split('<section id="s6">', 1)[0]
        self.assertIn("0 / 9,999", s3_part)
        self.assertIn("0 / 9,999", s4_part)
        self.assertIn("0 / 9,999", md)
        self.assertIn("wq-058", s4_part)
        self.assertIn("wq-059", s4_part)
        self.assertNotIn("wq-000", s4_part)
        self.assertIn("wq-059", s5_part)
        self.assertNotIn("wq-000", s5_part)
        # Accessible button hotspot with exact (ds, qid, topk) jump attributes & row data-topk
        self.assertIn('<button type="button" class="hotspot-qid"', html)
        self.assertIn('data-jump-ds="longmemeval"', html)
        self.assertIn('data-jump-topk="50"', html)
        self.assertIn('data-topk="50"', html)
        # 4-view column switcher + full stage latency/token columns + CSV export + Top-10 view linkage
        self.assertIn('id="q-view-tabs"', html)
        for v in ("overview", "latency", "token", "all"):
            self.assertIn(f'data-view-set="{v}"', html)
        self.assertIn('data-view="overview"', html)
        self.assertIn('value="local_ret_desc"', html)
        self.assertIn('id="q-export-csv"', html)
        self.assertIn('data-local-ret-ms="', html)
        self.assertIn('data-jump-view="token"', s4_part)
        self.assertIn('data-jump-view="latency"', s5_part)
        for stage_col_marker in ("v-lat", "v-tok", "本地引擎", "检索冷暖", "单题评测总计", "同历史", "记忆构建均摊", "均摊"):
            self.assertIn(stage_col_marker, s3_part)

    def test_review_guards_slow_chip_scale_legacy_fallback_failed_history_and_diff_basis(self) -> None:
        # 1) High admission throttling: slow chip threshold MUST align with all_ms P95 (not net_ms P95),
        #    so only top ~5% are marked data-slow="1" instead of 100%.
        n = 20
        questions = tuple(
            QuestionInfo(
                query_id=f"sq-{i:02d}",
                source_id="longmemeval",
                history_id="h_ok",
                canonical_family="single_fact_recall",
                raw_family="single",
                question=f"Slow test {i}?",
                reference_answers=("ok",),
            )
            for i in range(n)
        )
        outcomes = tuple(
            CutoffOutcome(
                query_id=f"sq-{i:02d}",
                source_id="longmemeval",
                history_id="h_ok",
                top_k=50,
                status="succeeded",
                metric_name="longmemeval_judge_pass_rate",
                score=1.0,
                passed=True,
                actual_k=5,
                model_answer="ok",
                judge_rationale="ok",
                retrieval_seconds=(600.0 + i * 10.0) / 1000.0,  # 600..790ms raw (with 500ms admission wait!)
                answer_seconds=1.0,
                judge_seconds=0.5,
            )
            for i in range(n)
        )
        events = tuple(
            TelemetryEvent(
                stage="embedding",
                phase="retrieval",
                source_id="longmemeval",
                history_id="h_ok",
                query_id=f"sq-{i:02d}",
                raw={
                    "stage": "embedding",
                    "upstream": 1,
                    "lookups": 1,
                    "hits": 0,
                    "misses": 1,
                    "status": 200,
                    "wall_ms": 550.0,
                    "upstream_http_ms": 50.0,
                    "admission_wait_ms": 500.0,  # net_ms is 100..290ms, raw is 600..790ms
                },
            )
            for i in range(n)
        )
        rep = build_daily_report(
            SubjectRunData(
                subject={"subject_id": "agent_memory", "subject_name": "Agent Memory", "subject_type": "agent_memory", "repository": "", "commit": "abc", "kit_commit": "def"},
                config_group={"name": "baseline_top50", "description": "", "method_fingerprint": "fp", "deployment_id": "dep", "cutoffs": [50], "primary_cutoff": 50, "workers": 4, "llm": {}, "embedding": {}, "system_params": {}, "cache_policy": {}},
                selection={"selection_key": "daily-422", "selection_digest": "sel"},
                run_id="slow-1",
                run_date="2026-12-03",
                started_at="2026-12-03T00:00:00+08:00",
                finished_at="2026-12-03T00:01:00+08:00",
                total_wall_seconds=60.0,
                cutoffs=(50,),
                primary_cutoff=50,
                histories=(
                    HistoryInfo("h_ok", "longmemeval", 50, 5.0, "succeeded", turn_ack_ms=(100.0,) * 50),
                    # Partial failed history (2 turns of 200 in 1.0s) MUST be excluded from write stats!
                    HistoryInfo("h_fail", "longmemeval", 200, 1.0, "failed", turn_ack_ms=(500.0, 500.0)),
                ),
                questions=questions,
                outcomes=outcomes,
                events=events,
            )
        )
        lw = rep["5_question_duration_by_stage"]["latency_profile"]["write"]
        self.assertEqual(lw["histories_count"], 1)
        self.assertEqual(lw["incomplete_histories_count"], 1)
        self.assertAlmostEqual(lw["effective_turn_ms"]["p50"], 100.0, places=1)
        html = render_daily_report_html(rep)
        # Only ~1-2 slowest rows should have data-slow="1", NEVER all 20!
        slow_marked = html.count('data-slow="1"')
        self.assertGreaterEqual(slow_marked, 1)
        self.assertLessEqual(slow_marked, 3)
        # 0-failed run still renders "全部收起"
        self.assertIn('data-bulk="collapse"', html)

        # 2) Legacy pre-Phase-49 report (no latency_profile, no retrieval_ms, no user_e2e_seconds)
        legacy_rep = json.loads(json.dumps(rep))
        legacy_rep["5_question_duration_by_stage"].pop("latency_profile", None)
        for qr in legacy_rep["5_question_duration_by_stage"]["questions"]:
            qr.pop("retrieval_ms", None)
            qr.pop("user_e2e_seconds", None)
        # Also inject untrusted row index to verify safe DOM id sanitization
        legacy_rep["3_question_results_and_accuracy"]["questions"][0]["index"] = '1" onclick="alert(1)'
        legacy_html = render_daily_report_html(legacy_rep)
        self.assertIn('data-filter-mode="slow"', legacy_html)
        self.assertIn("1.60", legacy_html)  # retrieval 0.6s + answer 1.0s fallback
        self.assertIn('id="diag-row-1"', legacy_html)
        self.assertNotIn('onclick="alert(1)', legacy_html)

        # 3) Later failed attempt must NOT overwrite an earlier succeeded attempt's history_status
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a1 = root / "attempt1"
            a2 = root / "attempt2"
            for d in (a1, a2):
                (d / "artifacts/canonical/histories").mkdir(parents=True)
                (d / "artifacts/canonical/queries").mkdir(parents=True)
                (d / "artifacts/canonical/histories/h1.json").write_text(
                    json.dumps({"source_id": "longmemeval", "history": {"history_id": "h1", "events": [{"event_id": str(i), "content": "hi"} for i in range(4)]}}),
                    encoding="utf-8",
                )
                (d / "artifacts/canonical/queries/q1.json").write_text(
                    json.dumps({"source_id": "longmemeval", "query": {"query_id": "q1", "history_id": "h1", "question": "Q1", "reference_answers": ["A"]}}),
                    encoding="utf-8",
                )
            # attempt1 succeeded first
            (a1 / "runtime/jobs").mkdir(parents=True)
            (a1 / "runtime/jobs/j_ok.json").write_text(
                json.dumps({"job": {"job_id": "j_ok", "kind": "history_build", "history_id": "h1", "status": "succeeded"}}),
                encoding="utf-8",
            )
            (a1 / "canonical-worker/history_build/j_ok").mkdir(parents=True)
            (a1 / "canonical-worker/history_build/j_ok/add_metrics.json").write_text(
                json.dumps({"wall_ms": 400.0, "turns": [{"wall_ms": 100.0}] * 4}),
                encoding="utf-8",
            )
            # attempt2 failed later
            (a2 / "runtime/jobs").mkdir(parents=True)
            (a2 / "runtime/jobs/j_fail.json").write_text(
                json.dumps({"job": {"job_id": "j_fail", "kind": "history_build", "history_id": "h1", "status": "failed"}}),
                encoding="utf-8",
            )
            (a2 / "canonical-worker/history_build/j_fail").mkdir(parents=True)
            (a2 / "canonical-worker/history_build/j_fail/add_metrics.json").write_text(
                json.dumps({"wall_ms": 50.0, "turns": [{"wall_ms": 50.0}]}),
                encoding="utf-8",
            )
            data_ord = collect_agent_memory_run(a1, include=(a2,))
            h1_ord = next(h for h in data_ord.histories if h.history_id == "h1")
            self.assertEqual(h1_ord.status, "succeeded")
            self.assertEqual(len(h1_ord.turn_ack_ms), 4)

        # 4) daily_diff renders explicit latency gate basis even when gate PASSES
        with tempfile.TemporaryDirectory() as tmp_d:
            d_root = Path(tmp_d)
            bd = d_root / "2026-12-01" / "base"
            hd = d_root / "2026-12-02" / "head"
            bd.mkdir(parents=True)
            hd.mkdir(parents=True)
            (bd / "daily_eval_report.json").write_text(json.dumps(rep), encoding="utf-8")
            (hd / "daily_eval_report.json").write_text(json.dumps(rep), encoding="utf-8")
            diff_doc = diff_runs(bd, hd)
            self.assertTrue(diff_doc["regression_gate"]["passed"])
            diff_md = render_daily_diff_markdown(diff_doc)
            diff_html = render_daily_diff_html(diff_doc)
            self.assertIn("检索门禁口径：", diff_md)
            self.assertIn("写入门禁口径：", diff_md)
            self.assertIn("检索门禁口径：", diff_html)
            self.assertIn("写入门禁口径：", diff_html)


if __name__ == "__main__":
    unittest.main()
