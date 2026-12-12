"""Unit tests for cross-day trend builder, HTML renderer, and unified theme."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.reporting.daily_report import (
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    build_daily_report,
    render_daily_report_html,
)
from mem_eval_workbench.reporting.diff import diff_runs, render_daily_diff_html
from mem_eval_workbench.reporting.summary import build_daily_summary, render_daily_summary_html
from mem_eval_workbench.reporting.theme import (
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    render_delta_bar_html,
    render_score_bar_html,
    render_stacked_bar_html,
    render_topbar_html,
)
from mem_eval_workbench.reporting.trend import (
    DAILY_TREND_SCHEMA_VERSION,
    build_daily_trend,
    render_daily_trend_html,
    render_daily_trend_markdown,
    write_daily_trend,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _minimal_report_for_trend(
    *,
    run_date: str,
    started_at: str,
    score_pct: float,
    **opts: Any,
) -> dict[str, Any]:
    planned: int = int(opts.get("planned", 100))
    succeeded: int = int(opts.get("succeeded", 100))
    selection_key: str = str(opts.get("selection_key", "daily-422"))
    commit: str = str(opts.get("commit", "1111aaaa"))
    completion_reason: str = str(opts.get("completion_reason", ""))
    repository: str = str(opts.get("repository", "https://gitcode.com/openJiuwen/agent-memory.git"))
    s1: dict[str, Any] = {
        "subject_id": "agent_memory",
        "subject_name": "Agent Memory",
        "subject_type": "agent_memory",
        "repository": repository,
        "commit": commit,
        "run_date": run_date,
        "started_at": started_at,
        "total_wall_seconds": 3600.0,
        "selection": {"selection_key": selection_key},
    }
    if completion_reason:
        s1["completion_reason"] = completion_reason
    return {
        "schema_version": 1,
        "generated_at": started_at,
        "1_test_subject": s1,
        "2_config_group": {
            "config_group": "baseline_top50",
            "primary_cutoff": 50,
            "cutoffs": [50],
            "llm": {"model": "deepseek-v3.2"},
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": 50,
            "overall_accuracy": {
                "planned_questions": planned,
                "succeeded_questions": succeeded,
                "overall_mean_score_percent": score_pct,
                "binary_accuracy_percent": score_pct,
            },
            "failure_diagnosis_summary": {
                "evidence_recall_at_k_percent": 82.0,
                "by_category": [{"code": "retrieval_miss", "count": 5}],
            },
            "questions": [],
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "all_llm": {"total_tokens": 500000},
                "all_embedding": {"total_tokens": 50000},
            }
        },
        "5_question_duration_by_stage": {
            "latency_profile": {
                "write": {"write_mode": "sync", "add_ack_ms": {"p50": 45.0, "p95": 110.0}},
                "retrieval": {
                    "net_ms": {"p50": 120.0, "p95": 240.0},
                    "local_engine_ms": {"p95": 180.0},
                },
                "user_e2e": {"net_seconds": {"p50": 2.1, "p95": 4.2}},
            }
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {"hit_rate_percent": 80.0},
            "embedding_cache": {"item_hit_rate_percent": 95.0},
        },
    }


def test_build_daily_trend_filters_smoke_fork_profile_suite_and_computes_deltas(
    tmp_path: Path,
) -> None:
    root = tmp_path / "reports"
    # Day 1: earlier complete (70%) + later complete (75%) + fork (99% excluded) + smoke (excluded)
    d1 = root / "2026-12-01"
    _write_json(
        d1 / "agent_memory__baseline_top50__01" / "daily_eval_report.json",
        _minimal_report_for_trend(
            run_date="2026-12-01", started_at="2026-12-01T02:00:00+08:00", score_pct=70.0
        ),
    )
    _write_json(
        d1 / "agent_memory__baseline_top50__02" / "daily_eval_report.json",
        _minimal_report_for_trend(
            run_date="2026-12-01", started_at="2026-12-01T05:00:00+08:00", score_pct=75.0
        ),
    )
    _write_json(
        d1 / "agent_memory__baseline_top50__fork" / "daily_eval_report.json",
        _minimal_report_for_trend(
            run_date="2026-12-01",
            started_at="2026-12-01T06:00:00+08:00",
            score_pct=99.0,
            repository="https://gitcode.com/alice/agent-memory.git",
        ),
    )
    _write_json(
        d1 / "agent_memory__baseline_top50__smoke" / "daily_eval_report.json",
        _minimal_report_for_trend(
            run_date="2026-12-01",
            started_at="2026-12-01T07:00:00+08:00",
            score_pct=100.0,
            selection_key="local-mini8-v1",
            planned=8,
            succeeded=8,
        ),
    )
    # Day 2: complete (78.5%) + incomplete time_boxed (archived)
    d2 = root / "2026-12-02"
    _write_json(
        d2 / "agent_memory__baseline_top50" / "daily_eval_report.json",
        _minimal_report_for_trend(
            run_date="2026-12-02",
            started_at="2026-12-02T03:00:00+08:00",
            score_pct=78.5,
            commit="2222bbbb",
        ),
    )
    _write_json(
        d2 / "agent_memory__baseline_top50__tb" / "daily_eval_report.json",
        _minimal_report_for_trend(
            run_date="2026-12-02",
            started_at="2026-12-02T04:00:00+08:00",
            score_pct=60.0,
            planned=100,
            succeeded=80,
            completion_reason="time_boxed",
        ),
    )
    # Day 3: profile_suite batch must be archived and excluded from primary trend
    d3 = root / "2026-12-03"
    _write_json(d3 / ".console-suite" / "suite.json", {"trigger_source": "profile_suite"})
    _write_json(
        d3 / "agent_memory__baseline_top50" / "daily_eval_report.json",
        _minimal_report_for_trend(
            run_date="2026-12-03", started_at="2026-12-03T03:00:00+08:00", score_pct=90.0
        ),
    )

    trend = build_daily_trend(root)
    assert trend["schema_version"] == DAILY_TREND_SCHEMA_VERSION
    assert trend["date_count"] == 3
    assert trend["primary_report_count"] == 2
    assert trend["archived_report_count"] == 5
    assert any(r.get("is_profile_suite") for r in trend["archived_rows"])
    p0, p1 = trend["primary_rows"]
    assert p0["overall_mean_score_percent"] == pytest.approx(75.0)
    assert p0["delta_mean_score_percent"] is None
    assert p1["overall_mean_score_percent"] == pytest.approx(78.5)
    assert p1["delta_mean_score_percent"] == pytest.approx(3.5)

    md = render_daily_trend_markdown(trend)
    assert "# 每日评测历史趋势报告" in md
    assert "78.5" in md
    assert "历史重跑与未完成/失败记录归档" in md

    root.chmod(0o700)
    paths = write_daily_trend(trend, root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    for key in ("json_path", "markdown_path", "html_path"):
        out_file = Path(paths[key])
        assert out_file.is_file()
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o644


def test_weekly_display_preserves_config_order_and_keeps_latest_period_first() -> None:
    current = {"run_date": "2026-12-12", "week": "2026-W50", "subject_id": "agent_memory"}
    rows = [
        dict(current, config_group="mnemotree_default_top50", date_dir="2026-12-12"),
        dict(current, config_group="baseline_top50", date_dir="2026-12-12_10-09-53"),
        dict(current, config_group="resurface_default_top50", date_dir="2026-12-12"),
        {"run_date": "2026-12-05", "week": "2026-W49", "config_group": "baseline_top50"},
    ]
    report = render_daily_trend_markdown(
        {"period": "weekly", "generated_at": "2026-12-12T11:00:00+08:00", "primary_rows": rows}
    )
    assert report.index("baseline_top50") < report.index("resurface_default_top50")
    assert report.index("resurface_default_top50") < report.index("mnemotree_default_top50")
    assert report.index("mnemotree_default_top50") < report.index("2026-12-05")


def test_trend_html_xss_escape_nan_sanitization_and_embed_invariants() -> None:
    row1 = {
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
    }
    row2 = {
        **row1,
        "run_date": "2026-12-02",
        "batch_id": "2026-12-02",
        "date_dir": "2026-12-02",
        "run_dir": "2026-12-02/agent_memory__baseline_top50",
        "commit": "2222bbbb",
        "overall_mean_score_percent": 78.2,
        "delta_mean_score_percent": 2.7,
        "report_html": "2026-12-02/agent_memory__baseline_top50/daily_eval_report.html",
    }
    trend = {
        "schema_version": 1,
        "generated_at": "2026-12-02T10:00:00+08:00",
        "reports_root": "/tmp/reports",
        "date_count": 2,
        "report_count": 2,
        "primary_report_count": 2,
        "archived_report_count": 0,
        "rows": [row1, row2],
        "primary_rows": [row1, row2],
        "archived_rows": [],
    }
    html_text = render_daily_trend_html(trend)
    assert "<svg" in html_text
    assert "2222bbbb" in html_text
    assert "LLM / Emb 缓存" in html_text
    assert "safeRelHref" in html_text
    assert "noopener,noreferrer" in html_text
    assert "<script src=" not in html_text
    assert "https://cdn" not in html_text
    assert "<!--</script>" not in html_text
    assert "<script>alert(1)" not in html_text
    assert "\\u003c!--\\u003c/script\\u003e" in html_text
    assert ":NaN" not in html_text
    bad_ctrl = [
        ord(ch)
        for ch in html_text
        if (ord(ch) < 0x20 and ch not in ("\t", "\r", "\n")) or ord(ch) == 0x7F
    ]
    assert bad_ctrl == []
    assert "[\\u0000-\\u001f\\u007f]" in html_text
    assert "useBatchAxis" in html_text
    assert "chart-popover" in html_text
    assert "mem-eval-daily-trend-height" in html_text
    assert "col-sticky-r" in html_text


def test_unified_theme_helpers_and_all_four_html_reports(tmp_path: Path) -> None:
    assert ':root[data-theme="dark"]' in REPORT_THEME_CSS
    assert ".warn-banner{" in REPORT_THEME_CSS
    assert "\n.warn{" not in REPORT_THEME_CSS
    assert "--surface-open:#2a1e16;" in REPORT_THEME_CSS
    assert "t!=='dark'&&t!=='light'" in THEME_INIT_SCRIPT

    topbar = render_topbar_html(
        breadcrumbs=[("首页", "../"), ("<script>x</script>", None)],
        badges=[("通过", "pass"), ("", "warn")],
    )
    assert 'id="theme-toggle"' in topbar
    assert "&lt;script&gt;x&lt;/script&gt;" in topbar
    assert "<script>x</script>" not in topbar

    assert "score-fill hi" in render_score_bar_html(82.5)
    assert "score-fill lo" in render_score_bar_html(-12.0)
    assert render_score_bar_html(float("nan")) == '<span class="muted">—</span>'
    assert render_score_bar_html(True) == '<span class="muted">—</span>'

    assert "+5.25%" in render_delta_bar_html(5.25)
    assert "-8.50%" in render_delta_bar_html(-8.5)
    assert render_delta_bar_html(float("inf")) == '<span class="badge neutral">—</span>'

    stacked = render_stacked_bar_html(
        [
            {"label": "提升", "value": 1.5, "display": "1.5题", "color": "var(--pass-bar)"},
            {"label": "注入", "value": 2, "color": "red;background:url(javascript:alert(1))"},
            {"label": "无效NaN", "value": float("nan"), "color": "#fff"},
        ],
        title="比例条",
        subtitle="3.5",
    )
    assert "1.5题" in stacked
    assert "javascript:" not in stacked
    assert "无效NaN" not in stacked
    assert render_stacked_bar_html([{"label": "x", "value": 0}]) == ""

    # All four HTML report types share unified theme, zero CDN, and zero raw control bytes
    base_dir = tmp_path / "2026-12-02" / "agent_memory__baseline_top50"
    date_dir = tmp_path / "2026-12-03"
    head_dir = date_dir / "agent_memory__baseline_top50"
    base_dir.mkdir(parents=True)
    head_dir.mkdir(parents=True)

    def _build_doc(run_date: str, commit: str, q1_ok: bool, q2_ok: bool) -> dict[str, Any]:
        return build_daily_report(
            SubjectRunData(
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
                    "cutoffs": [50],
                    "primary_cutoff": 50,
                    "llm": {"model": "deepseek-v3.2"},
                    "embedding": {"model": "bge-m3"},
                    "system_params": {},
                    "cache_policy": {},
                },
                selection={"selection_key": "daily-422"},
                run_id=f"run-{run_date}",
                run_date=run_date,
                started_at=f"{run_date}T08:00:00+08:00",
                finished_at=f"{run_date}T08:02:00+08:00",
                total_wall_seconds=120.0,
                cutoffs=(50,),
                primary_cutoff=50,
                histories=(HistoryInfo("h1", "longmemeval", 10, 5.0, "succeeded"),),
                questions=(
                    QuestionInfo(
                        "q1", "longmemeval", "h1", "single_fact_recall", "s", "Q1?", ("A",)
                    ),
                    QuestionInfo(
                        "q2", "longmemeval", "h1", "temporal_reasoning", "t", "Q2?", ("B",)
                    ),
                ),
                outcomes=(
                    CutoffOutcome(
                        "q1",
                        "longmemeval",
                        "h1",
                        50,
                        "succeeded",
                        "longmemeval_judge_pass_rate",
                        1.0 if q1_ok else 0.0,
                        q1_ok,
                        10,
                        "A" if q1_ok else "X",
                        "ok",
                    ),
                    CutoffOutcome(
                        "q2",
                        "longmemeval",
                        "h1",
                        50,
                        "succeeded",
                        "longmemeval_judge_pass_rate",
                        1.0 if q2_ok else 0.0,
                        q2_ok,
                        10,
                        "B" if q2_ok else "Y",
                        "ok",
                    ),
                ),
                events=(),
            )
        )

    _write_json(base_dir / "daily_eval_report.json", _build_doc("2026-12-02", "aaaa", True, False))
    head_doc = _build_doc("2026-12-03", "bbbb", False, True)
    _write_json(head_dir / "daily_eval_report.json", head_doc)
    (head_dir / "daily_eval_report.html").write_text("<html></html>", encoding="utf-8")

    diff_doc = diff_runs(base_dir, head_dir)
    summary_doc = build_daily_summary(date_dir)
    trend_doc = build_daily_trend(tmp_path)
    pages = {
        "daily_report": render_daily_report_html(head_doc),
        "daily_summary": render_daily_summary_html(summary_doc),
        "daily_diff": render_daily_diff_html(diff_doc),
        "daily_trend": render_daily_trend_html(trend_doc),
    }
    for name, html_text in pages.items():
        assert "data-theme" in html_text, name
        assert 'id="theme-toggle"' in html_text, name
        assert "mem-eval-report-theme" in html_text, name
        assert 'class="topbar"' in html_text, name
        assert "<script src=" not in html_text, name
        assert "https://cdn" not in html_text, name
        assert '<link rel="stylesheet"' not in html_text, name
        bad = [
            ord(c)
            for c in html_text
            if (ord(c) < 0x20 and c not in ("\t", "\r", "\n")) or ord(c) == 0x7F
        ]
        assert bad == [], name
