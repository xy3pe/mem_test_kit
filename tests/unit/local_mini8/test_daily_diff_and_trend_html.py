"""Unit tests for Phase 47: paired daily diff, regression gate boundaries, and hardened trend HTML."""

from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_diff import (  # noqa: E402
    build_regression_webhook_payload,
    diff_runs,
    render_daily_diff_html,
    render_daily_diff_markdown,
    write_daily_diff,
)
from daily_report import (  # noqa: E402
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    build_daily_report,
    render_daily_report_html,
)
from daily_summary import build_daily_summary, render_daily_summary_html  # noqa: E402
from daily_trend_html import render_daily_trend_html  # noqa: E402
from report_theme import (  # noqa: E402
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    render_delta_bar_html,
    render_score_bar_html,
    render_stacked_bar_html,
    render_topbar_html,
)


def _make_report_doc(
    *,
    run_date: str,
    commit: str,
    questions: list[dict],
    primary_cutoff: int = 50,
    planned: int | None = None,
    completion_reason: str = "",
    config_group: str = "baseline_top50",
) -> dict:
    succeeded = [q for q in questions if q.get("status") == "succeeded"]
    mean_score = (
        round(
            sum(float(q.get("score") or 0.0) for q in succeeded) * 100.0 / len(succeeded),
            2,
        )
        if succeeded
        else 0.0
    )
    subject = {
        "subject_id": "agent_memory",
        "subject_name": "Agent Memory",
        "subject_type": "agent_memory",
        "commit": commit,
        "run_date": run_date,
        "total_wall_seconds": 120.5,
        "selection": {"selection_key": "daily-422"},
    }
    if completion_reason:
        subject["completion_reason"] = completion_reason
    return {
        "schema_version": 1,
        "generated_at": f"{run_date}T08:00:00+08:00",
        "1_test_subject": subject,
        "2_config_group": {
            "config_group": config_group,
            "primary_cutoff": primary_cutoff,
            "cutoffs": [primary_cutoff],
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": primary_cutoff,
            "overall_accuracy": {
                "planned_questions": planned if planned is not None else len(questions),
                "succeeded_questions": len(succeeded),
                "overall_mean_score_percent": mean_score,
                "binary_accuracy_percent": mean_score,
            },
            "questions": questions,
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "all_llm": {"total_tokens": 10000},
                "all_embedding": {"total_tokens": 2000},
            },
            "questions": [],
        },
        "5_question_duration_by_stage": {
            "stage_summary_seconds": {},
            "questions": [],
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {"hit_rate_percent": 50.0},
            "embedding_cache": {"item_hit_rate_percent": 90.0},
        },
    }


def _make_q(
    source_id: str,
    query_id: str,
    *,
    score: float,
    passed: bool,
    diag_code: str,
    status: str = "succeeded",
    family: str = "single_fact_recall",
    top_k: int = 50,
    use_legacy_cutoff_key: bool = False,
) -> dict:
    row = {
        "source_id": source_id,
        "query_id": query_id,
        "status": status,
        "score": score,
        "passed": passed,
        "canonical_family": family,
        "question": f"Question {query_id}?",
        "reference_answers": ["gold answer"],
        "model_answer": "model answer",
        "diagnosis": {"code": diag_code, "label": diag_code},
        "evidence_check": {"gold_total": 1, "retrieved_hits": 1 if passed else 0},
    }
    if use_legacy_cutoff_key:
        row["cutoff"] = top_k
    else:
        row["top_k"] = top_k
    return row


class DailyDiffTests(unittest.TestCase):
    def test_paired_intersection_isolates_timeboxed_unpaired_and_triggers_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "2026-12-01" / "agent_memory__baseline_top50"
            head_dir = root / "2026-12-02" / "agent_memory__feature_top50"
            base_dir.mkdir(parents=True)
            head_dir.mkdir(parents=True)

            base_doc = _make_report_doc(
                run_date="2026-12-01",
                commit="aaaa1111bbbb",
                questions=[
                    _make_q("halumem", "q1|pipe\nline", score=1.0, passed=True, diag_code="passed"),
                    _make_q("perltqa_zh", "q2", score=1.0, passed=True, diag_code="passed"),
                    _make_q(
                        "longmemeval",
                        "q3",
                        score=0.0,
                        passed=False,
                        diag_code="answer_reasoning_error",
                        family="temporal_reasoning",
                    ),
                    _make_q("beam", "q4", score=0.0, passed=False, diag_code="retrieval_miss"),
                ],
                planned=4,
            )
            # Head was time-boxed (3/4 succeeded) and uses a different config_group (A/B diff)
            head_doc = _make_report_doc(
                run_date="2026-12-02",
                commit="cccc2222dddd",
                config_group="feature_top50",
                questions=[
                    _make_q("halumem", "q1|pipe\nline", score=0.0, passed=False, diag_code="retrieval_miss"),
                    _make_q("perltqa_zh", "q2", score=0.0, passed=False, diag_code="extraction_loss"),
                    _make_q(
                        "longmemeval",
                        "q3",
                        score=1.0,
                        passed=True,
                        diag_code="passed",
                        family="temporal_reasoning",
                    ),
                ],
                planned=4,
                completion_reason="time_boxed",
            )
            (base_dir / "daily_eval_report.json").write_text(
                json.dumps(base_doc), encoding="utf-8"
            )
            (head_dir / "daily_eval_report.json").write_text(
                json.dumps(head_doc), encoding="utf-8"
            )

            diff_doc = diff_runs(
                base_dir,
                head_dir,
                max_score_drop_pct=2.0,
                max_regressed_count=1,
            )
            summary = diff_doc["paired_summary"]
            self.assertEqual(summary["paired_count"], 3)
            self.assertEqual(summary["unpaired_base_only_count"], 1)
            self.assertEqual(summary["unpaired_head_only_count"], 0)
            self.assertAlmostEqual(summary["base_mean_score_percent"], 66.67, places=2)
            self.assertAlmostEqual(summary["head_mean_score_percent"], 33.33, places=2)
            self.assertAlmostEqual(summary["delta_mean_score_percent"], -33.33, places=1)
            self.assertEqual(summary["regressed_count"], 2)
            self.assertEqual(summary["improved_count"], 1)

            ds_names = {row["source_id"]: row["dataset_name"] for row in diff_doc["by_dataset"]}
            self.assertEqual(ds_names["halumem"], "HaluMem")
            self.assertEqual(ds_names["perltqa_zh"], "PerLTQA 中文")

            transitions = {
                (t["from_code"], t["to_code"]): t["count"]
                for t in diff_doc["root_cause_transitions"]
            }
            self.assertEqual(transitions[("passed", "retrieval_miss")], 1)
            self.assertEqual(transitions[("passed", "extraction_loss")], 1)
            self.assertEqual(transitions[("answer_reasoning_error", "passed")], 1)

            gate = diff_doc["regression_gate"]
            self.assertFalse(gate["passed"])
            self.assertTrue(gate["triggered"])
            self.assertGreaterEqual(len(gate["triggered_rules"]), 2)

            webhook = build_regression_webhook_payload(diff_doc)
            self.assertEqual(webhook["event"], "daily_evaluation_regression_alert")
            self.assertEqual(webhook["paired_count"], 3)
            self.assertEqual(len(webhook["top_regressions"]), 2)

            md_text = render_daily_diff_markdown(diff_doc)
            self.assertIn("q1\\|pipe line", md_text)
            self.assertIn("Top 50", md_text)
            self.assertIn("分题型配对对比", md_text)
            self.assertIn("单边/未完成题目隔离清单", md_text)
            self.assertIn("| 仅 Base 完成 | `q4` | BEAM | succeeded | missing |", md_text)

            out_dir = root / "diff-out"
            paths = write_daily_diff(diff_doc, out_dir)
            for key in ("json_path", "markdown_path", "html_path"):
                p = Path(paths[key])
                self.assertTrue(p.is_file())
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
            html_text = Path(paths["html_path"]).read_text(encoding="utf-8")
            self.assertNotIn("https://cdn", html_text)
            self.assertIn('id="diff-ds"', html_text)
            self.assertIn("HaluMem", html_text)
            self.assertIn("Base 独有 1", html_text)
            self.assertIn("单边/未完成题目隔离清单", html_text)
            self.assertIn(
                '<code>q4</code></td><td class="col-nowrap">BEAM</td><td class="col-nowrap">succeeded</td><td class="col-nowrap">missing</td>',
                html_text,
            )
            self.assertEqual(
                [item["query_id"] for item in diff_doc["unpaired"]["base_only"]],
                ["q4"],
            )

    def test_cutoff_compat_zero_paired_gate_and_threshold_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "base"
            head_dir = root / "head"
            base_dir.mkdir()
            head_dir.mkdir()

            base_doc = _make_report_doc(
                run_date="2026-12-01",
                commit="aaaa",
                questions=[
                    _make_q(
                        "locomo_refined",
                        "q1",
                        score=1.0,
                        passed=True,
                        diag_code="passed",
                        top_k=50,
                        use_legacy_cutoff_key=True,
                    ),
                ],
            )
            head_doc = _make_report_doc(
                run_date="2026-12-02",
                commit="bbbb",
                questions=[
                    _make_q(
                        "locomo_refined",
                        "q1",
                        score=1.0,
                        passed=True,
                        diag_code="passed",
                        top_k=50,
                        use_legacy_cutoff_key=False,
                    ),
                ],
            )
            (base_dir / "daily_eval_report.json").write_text(
                json.dumps(base_doc), encoding="utf-8"
            )
            (head_dir / "daily_eval_report.json").write_text(
                json.dumps(head_doc), encoding="utf-8"
            )

            # Explicit --cutoff 50 matches both legacy `cutoff` and canonical `top_k`
            d_ok = diff_runs(base_dir, head_dir, cutoff=50)
            self.assertEqual(d_ok["paired_summary"]["paired_count"], 1)
            self.assertTrue(d_ok["regression_gate"]["passed"])

            # Non-matching cutoff yields paired_count == 0 -> gate MUST fail closed!
            d_empty = diff_runs(base_dir, head_dir, cutoff=200)
            self.assertEqual(d_empty["paired_summary"]["paired_count"], 0)
            self.assertFalse(d_empty["regression_gate"]["passed"])
            self.assertEqual(
                d_empty["regression_gate"]["triggered_rules"][0]["rule"],
                "no_paired_questions",
            )

            # Invalid thresholds (NaN, negative, bool) fail closed with ValueError
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_score_drop_pct=float("nan"))
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_score_drop_pct=-1.0)
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_regressed_count=-1)
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_root_cause_spike=-2)

    def test_cross_cutoff_mismatch_empty_runs_negative_badge_deterministic_sha_and_nan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            top50_dir = root / "top50"
            top20_dir = root / "top20"
            empty_a = root / "empty_a"
            empty_b = root / "empty_b"
            for d in (top50_dir, top20_dir, empty_a, empty_b):
                d.mkdir()

            doc50 = _make_report_doc(
                run_date="2026-12-01",
                commit="a1",
                primary_cutoff=50,
                questions=[
                    _make_q("locomo_refined", "q1", score=-0.333, passed=False, diag_code="retrieval_miss", top_k=50),
                ],
            )
            doc50["1_test_subject"]["total_wall_seconds"] = float("nan")
            doc20 = _make_report_doc(
                run_date="2026-12-02",
                commit="b2",
                primary_cutoff=20,
                questions=[
                    _make_q("locomo_refined", "q1", score=1.0, passed=True, diag_code="passed", top_k=20),
                ],
            )
            (top50_dir / "daily_eval_report.json").write_text(json.dumps(doc50), encoding="utf-8")
            (top20_dir / "daily_eval_report.json").write_text(json.dumps(doc20), encoding="utf-8")

            # Cross-cutoff mismatch without --cutoff must fail closed
            with self.assertRaises(ValueError):
                diff_runs(top50_dir, top20_dir)

            # Negative continuous score renders "负分" badge and NaN metadata is sanitized cleanly
            d1 = diff_runs(top50_dir, top50_dir)
            d2 = diff_runs(top50_dir, top50_dir)
            self.assertEqual(d1["diff_content_sha256"], d2["diff_content_sha256"])
            self.assertIsNone(d1["base"]["total_wall_seconds"])
            paths = write_daily_diff(d1, root / "neg-out")
            json_text = Path(paths["json_path"]).read_text(encoding="utf-8")
            self.assertNotIn("NaN", json_text)
            html_text = Path(paths["html_path"]).read_text(encoding="utf-8")
            self.assertIn("负分 -0.333", html_text)

            # Two empty runs (0 questions, no --cutoff) must NOT silently pass gate!
            empty_doc = _make_report_doc(run_date="2026-12-01", commit="e1", questions=[], planned=0)
            (empty_a / "daily_eval_report.json").write_text(json.dumps(empty_doc), encoding="utf-8")
            (empty_b / "daily_eval_report.json").write_text(json.dumps(empty_doc), encoding="utf-8")
            d_zero = diff_runs(empty_a, empty_b)
            self.assertFalse(d_zero["regression_gate"]["passed"])
            self.assertEqual(
                d_zero["regression_gate"]["triggered_rules"][0]["rule"],
                "no_paired_questions",
            )


class DailyTrendHtmlTests(unittest.TestCase):
    def test_trend_html_xss_escape_nan_sanitization_and_cache_columns(self) -> None:
        trend = {
            "schema_version": 1,
            "generated_at": "2026-12-02T10:00:00+08:00",
            "reports_root": "/tmp/reports",
            "date_count": 2,
            "report_count": 2,
            "primary_report_count": 2,
            "archived_report_count": 0,
            "rows": [
                {
                    "run_date": "2026-12-01",
                    "batch_id": "2026-12-01",
                    "date_dir": "2026-12-01",
                    "run_dir": "2026-12-01/agent_memory__baseline_top50",
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "config_group": "baseline_top50",
                    "commit": "<!--</script><script>alert(1)</script>",
                    "selection_key": "daily-422",
                    "is_complete": True,
                    "is_primary_daily_run": True,
                    "planned_questions": 422,
                    "succeeded_questions": 422,
                    "overall_mean_score_percent": float("nan"),
                    "delta_mean_score_percent": None,
                    "evidence_recall_at_k_percent": 82.0,
                    "failure_diagnosis_counts": {"retrieval_miss": 30},
                    "llm_total_tokens": 500000,
                    "total_wall_seconds": 3600.0,
                    "llm_cache_hit_rate_percent": 80.0,
                    "embedding_cache_hit_rate_percent": 95.0,
                    "report_html": "javascript:alert(1)",
                },
                {
                    "run_date": "2026-12-02",
                    "batch_id": "2026-12-02",
                    "run_dir": "2026-12-02/agent_memory__baseline_top50",
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "config_group": "baseline_top50",
                    "commit": "2222bbbb",
                    "selection_key": "daily-422",
                    "is_complete": True,
                    "is_primary_daily_run": True,
                    "planned_questions": 422,
                    "succeeded_questions": 422,
                    "overall_mean_score_percent": 78.2,
                    "delta_mean_score_percent": 2.7,
                    "evidence_recall_at_k_percent": 85.0,
                    "failure_diagnosis_counts": {"retrieval_miss": 24},
                    "llm_total_tokens": 480000,
                    "total_wall_seconds": 3400.0,
                    "llm_cache_hit_rate_percent": 85.0,
                    "embedding_cache_hit_rate_percent": 99.0,
                    "report_html": "2026-12-02/agent_memory__baseline_top50/daily_eval_report.html",
                },
            ],
            "primary_rows": [],
            "archived_rows": [],
        }
        trend["primary_rows"] = list(trend["rows"])
        html_text = render_daily_trend_html(trend)
        self.assertIn("<svg", html_text)
        self.assertIn("2222bbbb", html_text)
        self.assertIn("LLM / Emb 缓存", html_text)
        self.assertIn("safeRelHref", html_text)
        self.assertIn("noopener,noreferrer", html_text)
        self.assertNotIn("<script src=", html_text)
        self.assertNotIn("https://cdn", html_text)
        # Raw script-breaking tokens and NaN must never appear in embedded JSON
        self.assertNotIn("<!--</script>", html_text)
        self.assertNotIn("<script>alert(1)", html_text)
        self.assertIn("\\u003c!--\\u003c/script\\u003e", html_text)
        self.assertNotIn(":NaN", html_text)
        # Critical regression guard: rendered HTML must NEVER contain raw NUL or ASCII control chars
        bad_ctrl = [
            ord(ch)
            for ch in html_text
            if (ord(ch) < 0x20 and ch not in ("\t", "\r", "\n")) or ord(ch) == 0x7F
        ]
        self.assertEqual(bad_ctrl, [])
        self.assertIn("[\\u0000-\\u001f\\u007f]", html_text)
        self.assertIn("s.charAt(0) === '/'", html_text)
        self.assertIn("useBatchAxis", html_text)
        self.assertIn("8h 兜底截断 (time_boxed)", html_text)
        self.assertIn("chart-popover", html_text)
        self.assertIn('id="grad-', html_text)
        self.assertIn("pop.style.display = 'none';", html_text)
        # Report/summary/footer links must open in a new tab and embed mode must strip nested chrome + sync height
        self.assertIn('target="_blank" rel="noopener noreferrer">报告 ↗</a>', html_text)
        self.assertIn('target="_blank" rel="noopener noreferrer">汇总 ↗</a>', html_text)
        self.assertIn('href="daily-trend.json" target="_blank" rel="noopener noreferrer"', html_text)
        self.assertIn("html.is-embed .topbar,html.is-embed header.page-head,html.is-embed footer{display:none!important}", html_text)
        self.assertIn("mem2-daily-trend-height", html_text)
        self.assertIn("col-sticky-r", html_text)
        self.assertIn('target="_blank" rel="noopener noreferrer">查看报告 ↗</a>', html_text)


class UnifiedReportThemeTests(unittest.TestCase):
    def test_report_theme_helpers_and_edge_cases(self) -> None:
        self.assertIn(':root[data-theme="dark"]', REPORT_THEME_CSS)
        self.assertIn(".warn-banner{", REPORT_THEME_CSS)
        self.assertNotIn("\n.warn{", REPORT_THEME_CSS)
        # Dark-mode sticky open row must use opaque background so scrolled text cannot bleed through
        self.assertIn("--surface-open:#2a1e16;", REPORT_THEME_CSS)
        # Only rows with data-target (expandable) get pointer cursor
        self.assertIn("tr.q-row[data-target]{cursor:pointer}", REPORT_THEME_CSS)
        self.assertNotIn(",tr.q-row{cursor:pointer}", REPORT_THEME_CSS)
        # Print media must reset dark-mode tokens to light ink and avoid break-inside:avoid on long .scroll tables
        print_block = REPORT_THEME_CSS.split("@media print{", 1)[1]
        self.assertIn(':root,:root[data-theme="dark"]{', print_block)
        self.assertIn("--ink:#0f172a;", print_block)
        self.assertIn(".scroll,details{box-shadow:none;overflow:visible}", print_block)
        self.assertNotIn(".card,.scroll,", print_block)
        # Theme init script validates persisted localStorage values
        self.assertIn("t!=='dark'&&t!=='light'", THEME_INIT_SCRIPT)

        topbar = render_topbar_html(
            breadcrumbs=[("首页", "../"), ("<script>x</script>", None)],
            badges=[("通过", "pass"), ("", "warn")],
        )
        self.assertIn('id="theme-toggle"', topbar)
        self.assertIn('href="../"', topbar)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", topbar)
        self.assertNotIn("<script>x</script>", topbar)
        self.assertIn('<span class="badge pass">通过</span>', topbar)

        self.assertIn("score-fill hi", render_score_bar_html(82.5))
        self.assertIn("score-fill mid", render_score_bar_html(55.0))
        self.assertIn("score-fill lo", render_score_bar_html(-12.0))
        self.assertIn("width:0.0%", render_score_bar_html(-12.0))
        self.assertIn("width:100.0%", render_score_bar_html(130.0))
        self.assertEqual(render_score_bar_html(float("nan")), '<span class="muted">—</span>')
        self.assertEqual(render_score_bar_html(True), '<span class="muted">—</span>')

        self.assertIn("delta-fill pos", render_delta_bar_html(5.25))
        self.assertIn("+5.25%", render_delta_bar_html(5.25))
        self.assertIn("delta-fill neg", render_delta_bar_html(-8.5))
        self.assertIn("-8.50%", render_delta_bar_html(-8.5))
        self.assertIn("0.00%", render_delta_bar_html(0.0))
        self.assertEqual(render_delta_bar_html(float("inf")), '<span class="badge neutral">—</span>')
        self.assertEqual(render_delta_bar_html(False), '<span class="badge neutral">—</span>')

        stacked = render_stacked_bar_html(
            [
                {"label": "提升", "value": 1.5, "display": "1.5题", "color": "var(--pass-bar)"},
                {"label": "注入", "value": 2, "color": "red;background:url(javascript:alert(1))"},
                {"label": "无效NaN", "value": float("nan"), "color": "#fff"},
                {"label": "无效Bool", "value": True, "color": "#fff"},
                {"label": "无效零", "value": 0, "color": "#fff"},
            ],
            title="比例条",
            subtitle="3.5",
        )
        self.assertIn("1.5题", stacked)
        self.assertNotIn("javascript:", stacked)
        self.assertIn("background:var(--accent)", stacked)
        self.assertNotIn("无效NaN", stacked)
        self.assertNotIn("无效Bool", stacked)
        self.assertEqual(render_stacked_bar_html([{"label": "x", "value": 0}]), "")

    def test_all_four_html_reports_share_unified_theme_zero_cdn_and_no_ctrl_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            date_dir = root / "2026-12-03"
            base_dir = root / "2026-12-02" / "agent_memory__baseline_top50"
            head_dir = date_dir / "agent_memory__baseline_top50"
            base_dir.mkdir(parents=True)
            head_dir.mkdir(parents=True)

            def _build_real_doc(run_date: str, commit: str, q1_ok: bool, q2_ok: bool) -> dict:
                run_data = SubjectRunData(
                    subject={
                        "subject_id": "agent_memory",
                        "subject_name": "Agent Memory",
                        "subject_type": "agent_memory",
                        "repository": "https://example.invalid/agent-memory",
                        "commit": commit,
                        "kit_commit": "8e70b5e",
                    },
                    config_group={
                        "name": "baseline_top50",
                        "description": "Baseline Top 50",
                        "method_fingerprint": "fp-demo",
                        "deployment_id": "dep-demo",
                        "cutoffs": [50],
                        "primary_cutoff": 50,
                        "workers": 4,
                        "llm": {
                            "model": "deepseek-v3.2",
                            "endpoint": "https://example.invalid",
                            "max_tokens": 4096,
                            "thinking_enabled": False,
                        },
                        "embedding": {
                            "model": "bge-m3",
                            "dimensions": 1024,
                            "digest": "dig-1",
                        },
                        "system_params": {"infer": True},
                        "cache_policy": {
                            "llm_cache_mode": "read-write",
                            "embedding_cache_mode": "read-write",
                        },
                    },
                    selection={"selection_key": "daily-422", "selection_digest": "sel-demo"},
                    run_id=f"run-{run_date}",
                    run_date=run_date,
                    started_at=f"{run_date}T08:00:00+08:00",
                    finished_at=f"{run_date}T08:02:00+08:00",
                    total_wall_seconds=120.0,
                    cutoffs=(50,),
                    primary_cutoff=50,
                    histories=(
                        HistoryInfo(
                            history_id="h1",
                            source_id="longmemeval",
                            event_count=10,
                            build_seconds=5.0,
                            status="succeeded",
                        ),
                    ),
                    questions=(
                        QuestionInfo(
                            query_id="q1",
                            source_id="longmemeval",
                            history_id="h1",
                            canonical_family="single_fact_recall",
                            raw_family="single-session-user",
                            question="Where does Alice live?",
                            reference_answers=("Shanghai",),
                        ),
                        QuestionInfo(
                            query_id="q2",
                            source_id="longmemeval",
                            history_id="h1",
                            canonical_family="temporal_reasoning",
                            raw_family="temporal",
                            question="When did Alice move?",
                            reference_answers=("2022",),
                        ),
                    ),
                    outcomes=(
                        CutoffOutcome(
                            query_id="q1",
                            source_id="longmemeval",
                            history_id="h1",
                            top_k=50,
                            status="succeeded",
                            metric_name="longmemeval_judge_pass_rate",
                            score=1.0 if q1_ok else 0.0,
                            passed=q1_ok,
                            actual_k=10,
                            model_answer="Shanghai" if q1_ok else "Beijing",
                            judge_rationale="ok" if q1_ok else "wrong",
                            retrieval_seconds=0.5,
                            answer_seconds=1.0,
                            judge_seconds=0.4,
                        ),
                        CutoffOutcome(
                            query_id="q2",
                            source_id="longmemeval",
                            history_id="h1",
                            top_k=50,
                            status="succeeded",
                            metric_name="longmemeval_judge_pass_rate",
                            score=1.0 if q2_ok else 0.0,
                            passed=q2_ok,
                            actual_k=10,
                            model_answer="2022" if q2_ok else "2019",
                            judge_rationale="ok" if q2_ok else "wrong",
                            retrieval_seconds=0.5,
                            answer_seconds=1.0,
                            judge_seconds=0.4,
                        ),
                    ),
                    events=(),
                )
                return build_daily_report(run_data)

            base_doc = _build_real_doc("2026-12-02", "aaaa1111", q1_ok=True, q2_ok=False)
            head_doc = _build_real_doc("2026-12-03", "bbbb2222", q1_ok=False, q2_ok=True)
            (base_dir / "daily_eval_report.json").write_text(json.dumps(base_doc), encoding="utf-8")
            (head_dir / "daily_eval_report.json").write_text(json.dumps(head_doc), encoding="utf-8")
            (head_dir / "daily_eval_report.html").write_text("<html></html>", encoding="utf-8")

            diff_doc = diff_runs(base_dir, head_dir)
            diff_html = render_daily_diff_html(diff_doc)
            report_html = render_daily_report_html(head_doc)
            summary_doc = build_daily_summary(date_dir)
            summary_html = render_daily_summary_html(summary_doc)
            # Legacy summary JSON omitting active_subject_runs must fall back cleanly
            legacy_summary = dict(summary_doc)
            legacy_summary.pop("active_subject_runs", None)
            legacy_summary_html = render_daily_summary_html(legacy_summary)
            self.assertIn(f"{summary_doc['total_subject_runs']} 个对象", legacy_summary_html)
            trend_html = render_daily_trend_html(
                {
                    "schema_version": 1,
                    "generated_at": "2026-12-03T10:00:00+08:00",
                    "reports_root": str(root),
                    "date_count": 1,
                    "report_count": 1,
                    "primary_report_count": 1,
                    "archived_report_count": 0,
                    "rows": [
                        {
                            "run_date": "2026-12-03",
                            "batch_id": "2026-12-03",
                            "date_dir": "2026-12-03",
                            "run_dir": "2026-12-03/agent_memory__baseline_top50",
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "config_group": "baseline_top50",
                            "commit": "bbbb2222",
                            "selection_key": "daily-422",
                            "is_complete": True,
                            "is_primary_daily_run": True,
                            "planned_questions": 2,
                            "succeeded_questions": 2,
                            "overall_mean_score_percent": 50.0,
                            "report_html": "2026-12-03/agent_memory__baseline_top50/daily_eval_report.html",
                        }
                    ],
                    "primary_rows": [],
                    "archived_rows": [],
                }
            )

            pages = {
                "daily_diff": diff_html,
                "daily_report": report_html,
                "daily_summary": summary_html,
                "daily_trend": trend_html,
            }
            for name, html_text in pages.items():
                with self.subTest(page=name):
                    self.assertIn("data-theme", html_text)
                    self.assertIn('id="theme-toggle"', html_text)
                    self.assertIn("mem2-report-theme", html_text)
                    self.assertIn('class="topbar"', html_text)
                    self.assertNotIn("<script src=", html_text)
                    self.assertNotIn("https://cdn", html_text)
                    self.assertNotIn('<link rel="stylesheet"', html_text)
                    bad_ctrl = [
                        ord(ch)
                        for ch in html_text
                        if (ord(ch) < 0x20 and ch not in ("\t", "\r", "\n")) or ord(ch) == 0x7F
                    ]
                    self.assertEqual(bad_ctrl, [], f"{name} emitted raw control chars")

            self.assertIn("stacked-bar", diff_html)
            self.assertIn("delta-track", diff_html)
            self.assertIn("score-track", diff_html)
            self.assertIn("side-regressed", diff_html)
            self.assertIn("side-improved", diff_html)
            self.assertIn("stacked-bar", report_html)
            self.assertIn('target="_blank" rel="noopener noreferrer">HTML</a>', summary_html)

    def test_daily_diff_flags_cache_contamination_and_renders_warning_in_md_and_html(
        self,
    ) -> None:
        base_doc = _make_report_doc(
            run_date="2026-12-01",
            commit="aaaa1111",
            questions=[
                _make_q("longmemeval", "q1", score=1.0, passed=True, diag_code="passed")
            ],
        )
        head_doc = _make_report_doc(
            run_date="2026-12-02",
            commit="bbbb2222",
            questions=[
                _make_q("longmemeval", "q1", score=1.0, passed=True, diag_code="passed")
            ],
        )
        base_doc["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"] = 0.0
        head_doc["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"] = 82.5

        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "base.json"
            head_path = Path(tmp) / "head.json"
            base_path.write_text(json.dumps(base_doc), encoding="utf-8")
            head_path.write_text(json.dumps(head_doc), encoding="utf-8")

            diff_doc = diff_runs(base_path, head_path)
            cache_cmp = diff_doc["latency_comparison"]["cache_comparability"]
            self.assertFalse(cache_cmp["comparable"])
            self.assertEqual(cache_cmp["status"], "not_comparable_due_to_cache")
            self.assertEqual(
                set(cache_cmp["warnings"]),
                {"cache_hit_rate_nonzero", "cache_hit_rate_diff_exceeds_5pct"},
            )
            self.assertEqual(cache_cmp["delta_llm_cache_hit_rate_percent"], 82.5)

            md = render_daily_diff_markdown(diff_doc)
            html = render_daily_diff_html(diff_doc)
            self.assertIn("not_comparable_due_to_cache", md)
            self.assertIn("not_comparable_due_to_cache", html)
            self.assertIn('class="warn-banner"', html)

            # Both runs at 0% cache hit rate -> comparable and no cache warning banner.
            head_doc["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"] = 0.0
            head_path.write_text(json.dumps(head_doc), encoding="utf-8")
            clean_diff = diff_runs(base_path, head_path)
            clean_cmp = clean_diff["latency_comparison"]["cache_comparability"]
            self.assertTrue(clean_cmp["comparable"])
            self.assertEqual(clean_cmp["status"], "comparable")
            self.assertEqual(clean_cmp["warnings"], [])
            self.assertNotIn(
                "not_comparable_due_to_cache", render_daily_diff_markdown(clean_diff)
            )
            self.assertNotIn(
                "not_comparable_due_to_cache", render_daily_diff_html(clean_diff)
            )

    def test_daily_diff_both_cold_e2e_excludes_warm_retrieval_rows(self) -> None:
        base_doc = _make_report_doc(
            run_date="2026-12-01",
            commit="aaaa1111",
            questions=[
                _make_q("longmemeval", "q1", score=1.0, passed=True, diag_code="passed"),
                _make_q("longmemeval", "q2", score=1.0, passed=True, diag_code="passed"),
            ],
        )
        head_doc = _make_report_doc(
            run_date="2026-12-02",
            commit="bbbb2222",
            questions=[
                _make_q("longmemeval", "q1", score=1.0, passed=True, diag_code="passed"),
                _make_q("longmemeval", "q2", score=1.0, passed=True, diag_code="passed"),
            ],
        )
        # q1: answer cold on both sides, but retrieval is warm on head -> MUST be excluded.
        # q2: answer cold and retrieval cold on both sides -> MUST be included.
        base_doc["5_question_duration_by_stage"]["questions"] = [
            {
                "source_id": "longmemeval",
                "query_id": "q1",
                "top_k": 50,
                "retrieval_ms": 100.0,
                "retrieval_net_ms": 100.0,
                "retrieval_cache_state": "cold",
                "answer_cache_state": "cold",
                "user_e2e_seconds": 2.0,
                "user_e2e_net_seconds": 2.0,
            },
            {
                "source_id": "longmemeval",
                "query_id": "q2",
                "top_k": 50,
                "retrieval_ms": 120.0,
                "retrieval_net_ms": 120.0,
                "retrieval_cache_state": "cold",
                "answer_cache_state": "cold",
                "user_e2e_seconds": 3.0,
                "user_e2e_net_seconds": 3.0,
            },
        ]
        head_doc["5_question_duration_by_stage"]["questions"] = [
            {
                "source_id": "longmemeval",
                "query_id": "q1",
                "top_k": 50,
                "retrieval_ms": 10.0,
                "retrieval_net_ms": 10.0,
                "retrieval_cache_state": "warm",
                "answer_cache_state": "cold",
                "user_e2e_seconds": 1.1,
                "user_e2e_net_seconds": 1.1,
            },
            {
                "source_id": "longmemeval",
                "query_id": "q2",
                "top_k": 50,
                "retrieval_ms": 130.0,
                "retrieval_net_ms": 130.0,
                "retrieval_cache_state": "cold",
                "answer_cache_state": "cold",
                "user_e2e_seconds": 3.2,
                "user_e2e_net_seconds": 3.2,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "base.json"
            head_path = Path(tmp) / "head.json"
            base_path.write_text(json.dumps(base_doc), encoding="utf-8")
            head_path.write_text(json.dumps(head_doc), encoding="utf-8")
            diff_doc = diff_runs(base_path, head_path)
            cold_e2e = diff_doc["latency_comparison"][
                "user_e2e_paired_both_cold_seconds"
            ]
            self.assertEqual(cold_e2e["paired_count"], 1)
            self.assertAlmostEqual(cold_e2e["base"]["p50"], 3.0)
            self.assertAlmostEqual(cold_e2e["head"]["p50"], 3.2)


if __name__ == "__main__":
    unittest.main()
