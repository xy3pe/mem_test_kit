"""Unit tests for the fixed-format 6-section single-subject daily report."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_report import (
    DAILY_REPORT_KIND,
    DAILY_REPORT_SCHEMA_VERSION,
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    TelemetryEvent,
    build_daily_report,
    render_daily_report_html,
    render_daily_report_markdown,
    write_daily_report,
)


def _sample_run_data(*, cutoffs=(50,), primary_cutoff=50) -> SubjectRunData:
    # 2 histories: h1 shared by 2 binary questions (locomo), h2 used by 1 continuous question (beam)
    histories = (
        HistoryInfo(
            history_id="h1",
            source_id="locomo_refined",
            event_count=100,
            build_seconds=20.0,
            status="succeeded",
        ),
        HistoryInfo(
            history_id="h2",
            source_id="beam",
            event_count=50,
            build_seconds=10.0,
            status="succeeded",
        ),
    )
    questions = (
        QuestionInfo(
            query_id="q1",
            source_id="locomo_refined",
            history_id="h1",
            canonical_family="single_fact_recall",
            raw_family="4",
            question="Where does Alice live?",
            reference_answers=("Shanghai",),
        ),
        QuestionInfo(
            query_id="q2",
            source_id="locomo_refined",
            history_id="h1",
            canonical_family="temporal_reasoning",
            raw_family="2",
            question="When did Alice move?",
            reference_answers=("2022",),
        ),
        QuestionInfo(
            query_id="q3",
            source_id="beam",
            history_id="h2",
            canonical_family="summarization",
            raw_family="summarization",
            question="Summarize Alice's plan. SSN 123-45-6789",
            rubric_items=("point A", "point B"),
        ),
    )
    outcomes = []
    events = [
        # h1 history build: 1 miss (1000 tokens), 1 hit (saved 400 tokens), 1 embedding batch (4 items, 2 hits)
        TelemetryEvent(
            stage="extract",
            phase="history_build",
            source_id="locomo_refined",
            history_id="h1",
            raw={
                "stage": "extract",
                "upstream": 1,
                "lookups": 1,
                "hits": 0,
                "misses": 1,
                "status": 200,
                "usage": {
                    "prompt_tokens": 800,
                    "completion_tokens": 200,
                    "total_tokens": 1000,
                },
            },
        ),
        TelemetryEvent(
            stage="dedup.single",
            phase="history_build",
            source_id="locomo_refined",
            history_id="h1",
            raw={
                "stage": "dedup.single",
                "upstream": 0,
                "lookups": 1,
                "hits": 1,
                "misses": 0,
                "status": 200,
                "cached_usage": {
                    "prompt_tokens": 350,
                    "completion_tokens": 50,
                    "total_tokens": 400,
                },
            },
        ),
        TelemetryEvent(
            stage="embedding",
            phase="history_build",
            source_id="locomo_refined",
            history_id="h1",
            raw={
                "stage": "embedding",
                "upstream": 1,
                "lookups": 4,
                "hits": 2,
                "misses": 2,
                "input_items": 4,
                "upstream_items": 2,
                "status": 200,
                "usage": {"prompt_tokens": 120, "total_tokens": 120},
            },
        ),
        # h2 history build: 1 miss (600 tokens), 1 fully cached embedding batch (3 items, 3 hits)
        TelemetryEvent(
            stage="extract",
            phase="history_build",
            source_id="beam",
            history_id="h2",
            raw={
                "stage": "extract",
                "upstream": 1,
                "lookups": 1,
                "hits": 0,
                "misses": 1,
                "status": 200,
                "usage": {
                    "prompt_tokens": 500,
                    "completion_tokens": 100,
                    "total_tokens": 600,
                },
            },
        ),
        TelemetryEvent(
            stage="embedding",
            phase="history_build",
            source_id="beam",
            history_id="h2",
            raw={
                "stage": "embedding",
                "upstream": 0,
                "lookups": 3,
                "hits": 3,
                "misses": 0,
                "input_items": 3,
                "upstream_items": 0,
                "status": 200,
            },
        ),
        # Retrieval embeddings for q1 (hit) and q2 (miss)
        TelemetryEvent(
            stage="embedding",
            phase="retrieval",
            source_id="locomo_refined",
            history_id="h1",
            query_id="q1",
            raw={
                "stage": "embedding",
                "upstream": 0,
                "lookups": 1,
                "hits": 1,
                "misses": 0,
                "input_items": 1,
                "upstream_items": 0,
                "status": 200,
            },
        ),
        TelemetryEvent(
            stage="embedding",
            phase="retrieval",
            source_id="locomo_refined",
            history_id="h1",
            query_id="q2",
            raw={
                "stage": "embedding",
                "upstream": 1,
                "lookups": 1,
                "hits": 0,
                "misses": 1,
                "input_items": 1,
                "upstream_items": 1,
                "status": 200,
                "usage": {"total_tokens": 20},
            },
        ),
    ]
    for k in cutoffs:
        outcomes.extend(
            [
                CutoffOutcome(
                    query_id="q1",
                    source_id="locomo_refined",
                    history_id="h1",
                    top_k=k,
                    status="succeeded",
                    metric_name="locomo_refined_judge_pass_rate",
                    score=1.0,
                    passed=True,
                    actual_k=min(k, 40),
                    model_answer="Shanghai",
                    judge_rationale="exact match",
                    retrieval_seconds=0.4,
                    answer_seconds=1.2,
                    judge_seconds=0.5,
                ),
                CutoffOutcome(
                    query_id="q2",
                    source_id="locomo_refined",
                    history_id="h1",
                    top_k=k,
                    status="succeeded",
                    metric_name="locomo_refined_judge_pass_rate",
                    score=0.0,
                    passed=False,
                    actual_k=min(k, 40),
                    model_answer="2020",
                    judge_rationale="wrong year",
                    retrieval_seconds=0.3,
                    answer_seconds=1.1,
                    judge_seconds=0.6,
                ),
                CutoffOutcome(
                    query_id="q3",
                    source_id="beam",
                    history_id="h2",
                    top_k=k,
                    status="succeeded",
                    metric_name="beam_rubric_mean",
                    score=0.5,
                    passed=None,
                    actual_k=min(k, 50),
                    model_answer="Summary with sk-secret12345678",
                    judge_rationale="1 of 2 rubric items",
                    retrieval_seconds=0.5,
                    answer_seconds=2.0,
                    judge_seconds=1.0,
                ),
            ]
        )
        # Answer + Judge events per cutoff
        events.extend(
            [
                TelemetryEvent(
                    stage="answer",
                    phase="answer",
                    source_id="locomo_refined",
                    history_id="h1",
                    query_id="q1",
                    top_k=k,
                    raw={
                        "stage": "answer",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "misses": 1,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 200,
                            "completion_tokens": 30,
                            "total_tokens": 230,
                        },
                    },
                ),
                TelemetryEvent(
                    stage="judge",
                    phase="judge",
                    source_id="locomo_refined",
                    history_id="h1",
                    query_id="q1",
                    top_k=k,
                    raw={
                        "stage": "judge",
                        "upstream": 0,
                        "lookups": 1,
                        "hits": 1,
                        "misses": 0,
                        "status": 200,
                        "cached_usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 10,
                            "total_tokens": 110,
                        },
                    },
                ),
                TelemetryEvent(
                    stage="answer",
                    phase="answer",
                    source_id="locomo_refined",
                    history_id="h1",
                    query_id="q2",
                    top_k=k,
                    raw={
                        "stage": "answer",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "misses": 1,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 210,
                            "completion_tokens": 20,
                            "total_tokens": 230,
                        },
                    },
                ),
                TelemetryEvent(
                    stage="judge",
                    phase="judge",
                    source_id="locomo_refined",
                    history_id="h1",
                    query_id="q2",
                    top_k=k,
                    raw={
                        "stage": "judge",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "misses": 1,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 110,
                            "completion_tokens": 15,
                            "total_tokens": 125,
                        },
                    },
                ),
                TelemetryEvent(
                    stage="answer",
                    phase="answer",
                    source_id="beam",
                    history_id="h2",
                    query_id="q3",
                    top_k=k,
                    raw={
                        "stage": "answer",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "misses": 1,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 400,
                            "completion_tokens": 80,
                            "total_tokens": 480,
                        },
                    },
                ),
                TelemetryEvent(
                    stage="judge",
                    phase="judge",
                    source_id="beam",
                    history_id="h2",
                    query_id="q3",
                    top_k=k,
                    raw={
                        "stage": "judge",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "misses": 1,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 150,
                            "completion_tokens": 25,
                            "total_tokens": 175,
                        },
                    },
                ),
            ]
        )

    return SubjectRunData(
        subject={
            "subject_id": "agent_memory",
            "subject_name": "Agent Memory",
            "subject_type": "agent_memory",
            "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
            "commit": "c64e5644",
            "kit_commit": "0992d551",
        },
        config_group={
            "name": "baseline_top50",
            "description": "Default baseline",
            "method_fingerprint": "mf-abc",
            "deployment_id": "dep-xyz",
            "cutoffs": list(cutoffs),
            "primary_cutoff": primary_cutoff,
            "workers": 5,
            "llm": {
                "model": "DeepSeek-V4.1-Flash-1017",
                "endpoint": "http://api.invalid/v1",
                "max_tokens": 65536,
                "thinking_enabled": False,
            },
            "embedding": {
                "model": "bge-m3:567m",
                "dimensions": 1024,
                "digest": "digest-1",
            },
            "system_params": {"infer": True, "classifier": "llm"},
            "cache_policy": {
                "llm_cache_mode": "read-write",
                "embedding_cache_mode": "read-write",
            },
        },
        selection={"selection_key": "local-mini8-v1", "selection_digest": "sel-digest"},
        run_id="daily-agent_memory-baseline_top50-001",
        run_date="2026-11-30",
        started_at="2026-11-30T02:00:00+08:00",
        finished_at="2026-11-30T02:01:00+08:00",
        total_wall_seconds=60.0,
        cutoffs=cutoffs,
        primary_cutoff=primary_cutoff,
        histories=histories,
        questions=questions,
        outcomes=tuple(outcomes),
        events=tuple(events),
    )


class DailyReportTests(unittest.TestCase):
    def test_snapshot_page_embeds_only_the_archived_native_document(self):
        from evaluation.storage.profile_yaml import freeze
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            document = {"llm":{"archived":{"target":"openai","params":{"llm_model":"</script><bad>"}}}}
            ref = freeze(root, "冻结时的名称", document)
            report = build_daily_report(_sample_run_data())
            report["2_config_group"]["profile_metadata"] = {"config_snapshot":ref}
            paths = write_daily_report(report, root)
            detail = Path(paths["config_path"]).read_text()
            content = detail.split('id="snapshot-data">', 1)[1].split("</script>", 1)[0]
            snapshot = json.loads(content)
            self.assertEqual(snapshot["record"]["native_config"], document)
            self.assertEqual(snapshot["yaml"], (root / ref["file"]).read_text())
            self.assertEqual(snapshot["record"]["name"], "冻结时的名称")
            self.assertIn("mountProfileDetail(", detail)
            self.assertNotIn("mountSnapshotCanvas(", detail)
            self.assertIn(ref["file"], detail)
            self.assertIn('data-nav="config"', detail)
            self.assertNotIn("</script><bad>", detail)
            self.assertIn('rel="noopener noreferrer">冻结时的名称</a>', Path(paths["html_path"]).read_text())
            (root / ref["file"]).write_text("globals: {}")
            with self.assertRaisesRegex(ValueError, "校验失败"):
                write_daily_report(report, root)

    def test_report_links_to_its_own_readonly_configuration(self) -> None:
        report = build_daily_report(_sample_run_data())
        config = report["2_config_group"]
        config["system_params"]["canonical_profile"] = {"overrides": {"example": "<script>unsafe()</script>"}}
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_daily_report(report, tmp)
            html = Path(paths["html_path"]).read_text()
            link = '<a href="daily_eval_config.html" target="_blank" rel="noopener noreferrer">baseline_top50</a>'
            self.assertEqual(html.count(link), 2)
            self.assertIn(f"{link} — Default baseline", html)
            detail = (Path(tmp) / "daily_eval_config.html").read_text()
            for value in ("只读", "Agent Memory", "baseline_top50", "mf-abc", "canonical_profile",
                          "DeepSeek-V4.1-Flash-1017", "embedding", "llm_cache_mode"):
                self.assertIn(value, detail)
            self.assertNotIn("<script>unsafe()", detail)
            payload = json.loads(detail.split('id="snapshot-data">', 1)[1].split("</script>", 1)[0])
            self.assertTrue(payload["partial"])
            self.assertEqual(yaml.safe_load(payload["yaml"]), {
                "globals": {"add_infer": True}, "classifier": {"default": {"target": "llm"}},
            })
            self.assertEqual(yaml.safe_load(payload["yaml"]), payload["record"]["native_config"])
            self.assertIn("部分配置", payload["yaml"].splitlines()[0])
            self.assertIn("mountProfileDetail(", detail)

    def test_old_sdk_detail_requires_the_public_profile_used_by_the_target(self) -> None:
        from evaluation.control import console_sdk_profile as sdk
        from report_config import _snapshot_data
        report = build_daily_report(_sample_run_data())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            root.mkdir()
            public = {"profile": sdk.EXAMPLE, "bindings": {"prefix": "not-part-of-yaml"}}
            path = root.parent / "sdk-profile.json"
            path.write_text(json.dumps(public))
            report["2_config_group"]["system_params"]["sdk_profile_digest"] = sdk.digest(public)
            snapshot = _snapshot_data(report, root)
            self.assertEqual(snapshot["record"]["native_config"], sdk.EXAMPLE)
            self.assertNotIn("not-part-of-yaml", snapshot["yaml"])
            public["bindings"] = {}
            path.write_text(json.dumps(public))
            with self.assertRaisesRegex(ValueError, "校验失败"):
                _snapshot_data(report, root)

    def test_fixed_six_sections_and_exact_reconciliation(self) -> None:
        data = _sample_run_data()
        report = build_daily_report(data, generated_at="2026-11-30T02:05:00+08:00")

        self.assertEqual(report["schema_version"], DAILY_REPORT_SCHEMA_VERSION)
        self.assertEqual(report["report_kind"], DAILY_REPORT_KIND)
        for key in (
            "1_test_subject",
            "2_config_group",
            "3_question_results_and_accuracy",
            "4_question_token_usage_by_stage",
            "5_question_duration_by_stage",
            "6_cache_hit_rate_stats",
        ):
            self.assertIn(key, report)

        # Deterministic digest
        report2 = build_daily_report(data, generated_at="2026-11-30T02:05:00+08:00")
        self.assertEqual(
            report["report_content_sha256"], report2["report_content_sha256"]
        )

        # Section 3: accuracy (scores: 1.0, 0.0, 0.5 -> mean = 0.5; binary 1/2 = 50%; continuous 0.5)
        acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
        self.assertEqual(acc["planned_questions"], 3)
        self.assertEqual(acc["succeeded_questions"], 3)
        self.assertAlmostEqual(acc["overall_mean_score"], 0.5)
        self.assertEqual(acc["binary_correct"], 1)
        self.assertEqual(acc["binary_total"], 2)
        self.assertAlmostEqual(acc["binary_accuracy"], 0.5)
        self.assertAlmostEqual(acc["continuous_mean_score"], 0.5)

        # PII / Secret redaction in question & answer text
        q3_row = next(
            r
            for r in report["3_question_results_and_accuracy"]["questions"]
            if r["query_id"] == "q3"
        )
        self.assertNotIn("123-45-6789", q3_row["question"])
        self.assertNotIn("sk-secret12345678", q3_row["model_answer"])

        # Section 4: Zero double counting for shared history h1!
        s4 = report["4_question_token_usage_by_stage"]
        total_llm = s4["totals_by_stage"]["all_llm"]["total_tokens"]
        # history: 1000 + 600 = 1600; answer: 230 + 230 + 480 = 940; judge: 0 + 125 + 175 = 300; total = 2840
        self.assertEqual(total_llm, 2840)
        allocated_sum = sum(r["allocated_llm_total_tokens"] for r in s4["questions"])
        self.assertAlmostEqual(allocated_sum, total_llm, places=2)
        total_llm_logical = s4["totals_by_stage"]["all_llm"]["logical_total_tokens"]
        # logical = actual (2840) + saved (400 dedup + 110 q1 judge) = 3350
        self.assertEqual(total_llm_logical, 3350)
        allocated_logical_sum = sum(
            r["allocated_llm_logical_total_tokens"] for r in s4["questions"]
        )
        self.assertAlmostEqual(allocated_logical_sum, total_llm_logical, places=2)
        q1_tok = next(r for r in s4["questions"] if r["query_id"] == "q1")
        self.assertEqual(q1_tok["history_shared_by"], 2)
        self.assertEqual(q1_tok["stages"]["history_build_raw"]["total_tokens"], 1000)
        self.assertEqual(
            q1_tok["stages"]["history_build_raw"]["logical_total_tokens"], 1400
        )
        self.assertAlmostEqual(
            q1_tok["stages"]["history_build_allocated"]["total_tokens"], 500.0
        )
        self.assertAlmostEqual(
            q1_tok["stages"]["history_build_allocated"]["logical_total_tokens"], 700.0
        )
        self.assertEqual(q1_tok["stages"]["judge"]["total_tokens"], 0)
        self.assertEqual(q1_tok["stages"]["judge"]["logical_total_tokens"], 110)
        self.assertEqual(q1_tok["query_llm_total_tokens"], 230)
        self.assertEqual(q1_tok["query_llm_logical_total_tokens"], 340)

        # Embedding tokens reconcile too (120 + 20 = 140)
        total_embed = s4["totals_by_stage"]["all_embedding"]["total_tokens"]
        self.assertEqual(total_embed, 140)
        alloc_embed_sum = sum(r["allocated_embedding_tokens"] for r in s4["questions"])
        self.assertAlmostEqual(alloc_embed_sum, total_embed, places=2)

        # Section 5: Per-question duration by stage
        s5 = report["5_question_duration_by_stage"]
        q1_dur = next(r for r in s5["questions"] if r["query_id"] == "q1")
        self.assertAlmostEqual(q1_dur["stages_seconds"]["history_build_raw"], 20.0)
        self.assertAlmostEqual(
            q1_dur["stages_seconds"]["history_build_allocated"], 10.0
        )
        self.assertAlmostEqual(q1_dur["stages_seconds"]["retrieval"], 0.4)
        self.assertAlmostEqual(q1_dur["stages_seconds"]["answer"], 1.2)
        self.assertAlmostEqual(q1_dur["stages_seconds"]["judge"], 0.5)
        self.assertAlmostEqual(q1_dur["query_total_seconds"], 2.1)
        self.assertAlmostEqual(q1_dur["allocated_total_seconds"], 12.1)

        # Section 6: LLM + Embedding cache hit rates
        s6 = report["6_cache_hit_rate_stats"]
        # LLM: 9 lookups (extract x2, dedup x1, answer x3, judge x3), 2 hits (dedup + q1 judge)
        self.assertEqual(s6["llm_cache"]["lookups"], 9)
        self.assertEqual(s6["llm_cache"]["hits"], 2)
        self.assertAlmostEqual(s6["llm_cache"]["hit_rate_percent"], round(200 / 9, 2))
        self.assertEqual(s6["llm_cache"]["saved_tokens"], 510)  # 400 + 110
        # Embedding: 9 item lookups (4+3+1+1), 6 item hits (2+3+1+0) -> 66.67%
        self.assertEqual(s6["embedding_cache"]["item_lookups"], 9)
        self.assertEqual(s6["embedding_cache"]["item_hits"], 6)
        self.assertAlmostEqual(s6["embedding_cache"]["item_hit_rate_percent"], 66.67)
        # Batches: 4 lookups, 2 fully cached (h2 + q1), 1 partially cached (h1)
        self.assertEqual(s6["embedding_cache"]["batch_lookups"], 4)
        self.assertEqual(s6["embedding_cache"]["fully_cached_batches"], 2)
        self.assertEqual(s6["embedding_cache"]["partially_cached_batches"], 1)
        self.assertAlmostEqual(
            s6["embedding_cache"]["batch_full_hit_rate_percent"], 50.0
        )

    def test_multi_cutoff_reconciles_totals_and_renders_all_formats(self) -> None:
        data = _sample_run_data(cutoffs=(10, 50), primary_cutoff=50)
        report = build_daily_report(data, generated_at="2026-11-30T02:05:00+08:00")
        s4 = report["4_question_token_usage_by_stage"]
        total_llm = s4["totals_by_stage"]["all_llm"]["total_tokens"]
        allocated_sum = sum(r["allocated_llm_total_tokens"] for r in s4["questions"])
        self.assertAlmostEqual(allocated_sum, total_llm, places=2)
        total_llm_logical = s4["totals_by_stage"]["all_llm"]["logical_total_tokens"]
        allocated_logical_sum = sum(
            r["allocated_llm_logical_total_tokens"] for r in s4["questions"]
        )
        self.assertAlmostEqual(allocated_logical_sum, total_llm_logical, places=2)
        self.assertEqual(
            len(
                report["3_question_results_and_accuracy"]["overall_accuracy"][
                    "by_cutoff"
                ]
            ),
            2,
        )

        md = render_daily_report_markdown(report)
        html = render_daily_report_html(report)
        console_report = {**report, "2_config_group": {**report["2_config_group"], "config_group": "console",
                                                      "description": "本地任务控制台"}}
        console_html = render_daily_report_html(console_report)
        self.assertIn('href="/#/tasks"', console_html)
        self.assertNotIn('href="../../daily-trend.html"', console_html)
        for heading in (
            "1. 测试对象",
            "2. 配置组",
            "3. 每道题的结果与总正确率",
            "4. 每道题的 Token 消耗（分阶段）",
            "5. 每道题的执行时间（分阶段）",
            "6. LLM 缓存与 Embedding 缓存命中率统计",
        ):
            self.assertIn(heading, md)
            self.assertIn(heading, html)
        self.assertIn("# 每日评测报告 —", md)
        self.assertIn("每日评测报告 ·", html)
        for internal_jargon in (
            "固定格式报告",
            "Schema v",
            "灌历史",
            "二元",
            "查库",
            "主档",
        ):
            self.assertNotIn(internal_jargon, md)
            self.assertNotIn(internal_jargon, html)

        with tempfile.TemporaryDirectory() as tmp:
            paths = write_daily_report(report, tmp)
            for key in ("json_path", "markdown_path", "html_path"):
                self.assertTrue(Path(paths[key]).is_file())
            loaded = json.loads(Path(paths["json_path"]).read_text(encoding="utf-8"))
            self.assertEqual(
                loaded["report_content_sha256"], report["report_content_sha256"]
            )

    def test_upstream_only_stage_latencies_exclude_cache_hits(self) -> None:
        data = _sample_run_data(cutoffs=(50,), primary_cutoff=50)
        report = build_daily_report(data, generated_at="2026-11-30T02:05:00+08:00")
        s5 = report["5_question_duration_by_stage"]
        upstream = s5["summary"]["upstream_only_by_stage_seconds"]
        # In _sample_run_data: q1/q2/q3 answers are cold (1.2s, 1.1s, 2.0s);
        # q1 judge is warm/hit (0.5s) while q2/q3 judges are cold (0.6s, 1.0s).
        self.assertEqual(upstream["answer"]["wall_sample_count"], 3)
        self.assertEqual(upstream["answer"]["upstream_sample_count"], 3)
        self.assertEqual(upstream["answer"]["cache_hit_rate_percent"], 0.0)
        self.assertEqual(upstream["judge"]["wall_sample_count"], 3)
        self.assertEqual(upstream["judge"]["upstream_sample_count"], 2)
        self.assertAlmostEqual(
            upstream["judge"]["cache_hit_rate_percent"], 33.33, places=2
        )
        self.assertAlmostEqual(upstream["judge"]["mean"], 0.8, places=4)
        self.assertAlmostEqual(
            s5["summary"]["by_stage_seconds"]["judge"]["mean"], 0.7, places=4
        )
        self.assertEqual(upstream["query_total"]["wall_sample_count"], 3)
        self.assertEqual(upstream["query_total"]["upstream_sample_count"], 2)
        lp_up = s5["latency_profile"]["llm_upstream"]
        self.assertEqual(lp_up["answer_cold_count"], 3)
        self.assertEqual(lp_up["answer_warm_count"], 0)
        self.assertEqual(lp_up["judge_cold_count"], 2)
        self.assertEqual(lp_up["judge_warm_count"], 1)


if __name__ == "__main__":
    unittest.main()
