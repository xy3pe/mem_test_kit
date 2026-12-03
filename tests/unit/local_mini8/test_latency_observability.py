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
    render_daily_report_html,
    render_daily_report_markdown,
)
from daily_runner import build_daily_trend  # noqa: E402
from daily_summary import build_daily_summary, render_daily_summary_html  # noqa: E402
from daily_trend_html import render_daily_trend_html  # noqa: E402
from latency_stats import (  # noqa: E402
    classify_write_history,
    compute_distribution,
    evaluate_latency_gate,
    history_length_bucket,
)
from report_theme import render_delta_bar_html  # noqa: E402
from response_transport import LocalTransport  # noqa: E402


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
            self.assertTrue(lat_cmp["retrieval_gate"]["triggered"])
            self.assertTrue(lat_cmp["write"]["gate"]["triggered"])
            self.assertFalse(diff_doc["regression_gate"]["passed"])
            rule_names = {r["rule"] for r in diff_doc["regression_gate"]["triggered_rules"]}
            self.assertIn("max_retrieval_p95_increase_pct", rule_names)
            self.assertIn("max_add_turn_p95_increase_pct", rule_names)

            diff_md = render_daily_diff_markdown(diff_doc)
            diff_html = render_daily_diff_html(diff_doc)
            self.assertIn("配对时延对比", diff_md)
            self.assertIn("配对时延对比", diff_html)
            self.assertIn("badge fail", diff_html)

            # Verify daily_trend extracts latency fields & trend HTML renders metric switcher tabs
            trend_doc = build_daily_trend(root)
            head_trend_row = [r for r in trend_doc["primary_rows"] if r["run_date"] == "2026-12-03"][0]
            self.assertAlmostEqual(head_trend_row["add_turn_p50_ms"], 20.0, places=1)
            self.assertAlmostEqual(head_trend_row["retrieval_local_p95_ms"], 260.0, places=1)
            self.assertAlmostEqual(head_trend_row["user_e2e_p50_s"], 1.58, places=2)
            trend_html = render_daily_trend_html(trend_doc)
            self.assertIn('id="metric-tabs"', trend_html)
            self.assertIn('data-metric="retrieval_local_p95"', trend_html)
            self.assertIn('data-metric="add_turn_p50"', trend_html)
            self.assertIn('data-metric="user_e2e_p50"', trend_html)


if __name__ == "__main__":
    unittest.main()
