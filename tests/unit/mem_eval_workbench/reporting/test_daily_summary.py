"""Unit tests for the v2 daily multi-subject comparison and summary report."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.reporting.summary import (
    DAILY_SUMMARY_KIND,
    DAILY_SUMMARY_SCHEMA_VERSION,
    SUMMARY_FILENAMES,
    build_daily_summary,
    build_task_comparison,
    generate_daily_summary,
    render_daily_summary_html,
    render_daily_summary_markdown,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _make_subject_report(
    *,
    q_outcomes: list[tuple[str, str, str, float | None, bool | None, str, str]],
    **opts: Any,
) -> dict[str, Any]:
    subject_id: str = str(opts.get("subject_id", "agent_memory"))
    subject_name: str = str(opts.get("subject_name", "Agent Memory"))
    subject_type: str = str(opts.get("subject_type", "agent_memory"))
    config_group: str = str(opts.get("config_group", "baseline_top50"))
    run_date: str = str(opts.get("run_date", "2026-11-30"))
    selection_key: str = str(opts.get("selection_key", "daily-v1"))
    llm_tokens: int = int(opts.get("llm_tokens", 1000))
    embed_tokens: int = int(opts.get("embed_tokens", 100))
    wall_seconds: float = float(opts.get("wall_seconds", 10.0))
    llm_hit_pct: float = float(opts.get("llm_hit_pct", 20.0))
    embed_hit_pct: float = float(opts.get("embed_hit_pct", 50.0))
    succeeded = [q for q in q_outcomes if q[5] == "succeeded"]
    scored = [float(q[3]) for q in succeeded if q[3] is not None]
    binary = [q for q in succeeded if q[4] is not None]
    binary_correct = sum(1 for q in binary if q[4])
    continuous = [q for q in succeeded if q[4] is None and q[3] is not None]

    by_ds: dict[str, list[Any]] = {}
    for q in q_outcomes:
        by_ds.setdefault(q[0], []).append(q)
    by_dataset = []
    for src, rows in sorted(by_ds.items()):
        valid = [r for r in rows if r[5] == "succeeded" and r[3] is not None]
        bin_rows = [r for r in valid if r[4] is not None]
        by_dataset.append(
            {
                "source_id": src,
                "dataset_name": src.upper(),
                "metric_name": f"{src}_metric",
                "planned_questions": len(rows),
                "succeeded_questions": len(valid),
                "binary_correct": sum(1 for r in bin_rows if r[4]) if bin_rows else None,
                "binary_total": len(bin_rows),
                "mean_score": round(sum(float(r[3]) for r in valid) / len(valid), 6)
                if valid
                else None,
            }
        )

    mean_score = (sum(scored) / len(scored)) if scored else None
    return {
        "schema_version": 1,
        "report_kind": "daily_subject_evaluation_report",
        "generated_at": f"{run_date}T03:00:00+08:00",
        "1_test_subject": {
            "subject_id": subject_id,
            "subject_name": subject_name,
            "subject_type": subject_type,
            "repository": "https://example.invalid/repo.git",
            "commit": "abcdef123456",
            "kit_commit": "112233445566",
            "run_id": f"daily-{subject_id}-{config_group}-001",
            "run_date": run_date,
            "started_at": f"{run_date}T02:00:00+08:00",
            "finished_at": f"{run_date}T02:10:00+08:00",
            "total_wall_seconds": wall_seconds,
            "selection": {
                "selection_key": selection_key,
                "selection_digest": f"digest-{selection_key}",
                "dataset_count": len(by_ds),
                "history_count": 2,
                "question_count": len(q_outcomes),
                "event_count": 200,
                "datasets": sorted(by_ds),
            },
        },
        "2_config_group": {
            "config_group": config_group,
            "description": f"{subject_name} {config_group}",
            "cutoffs": [50],
            "primary_cutoff": 50,
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": 50,
            "overall_accuracy": {
                "planned_questions": len(q_outcomes),
                "succeeded_questions": len(succeeded),
                "failed_questions": len(q_outcomes) - len(succeeded),
                "blocked_questions": 0,
                "overall_mean_score": round(mean_score, 6) if mean_score is not None else None,
                "overall_mean_score_percent": round(mean_score * 100.0, 2)
                if mean_score is not None
                else None,
                "binary_correct": binary_correct,
                "binary_total": len(binary),
                "binary_accuracy_percent": round(binary_correct * 100.0 / len(binary), 2)
                if binary
                else None,
                "continuous_count": len(continuous),
                "continuous_mean_score": round(
                    sum(float(q[3]) for q in continuous) / len(continuous), 4
                )
                if continuous
                else None,
                "by_dataset": by_dataset,
            },
            "questions": [
                {
                    "index": idx,
                    "source_id": q[0],
                    "dataset_name": q[0].upper(),
                    "query_id": q[1],
                    "history_id": f"h-{q[0]}",
                    "canonical_family": q[2],
                    "raw_family": q[2],
                    "top_k": 50,
                    "is_primary_cutoff": True,
                    "status": q[5],
                    "metric_name": f"{q[0]}_metric",
                    "score": q[3],
                    "passed": q[4],
                    "result_label": q[6],
                    "actual_k": 50,
                    "question": f"Sample question for {q[1]}?",
                }
                for idx, q in enumerate(q_outcomes, start=1)
            ],
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "history_build": {
                    "total_tokens": llm_tokens // 2,
                    "logical_total_tokens": llm_tokens // 2,
                    "embedding_tokens": embed_tokens // 2,
                    "upstream_requests": 10,
                },
                "retrieval": {
                    "total_tokens": 0,
                    "logical_total_tokens": 0,
                    "embedding_tokens": embed_tokens // 2,
                    "upstream_requests": 4,
                },
                "answer": {
                    "total_tokens": llm_tokens // 4,
                    "logical_total_tokens": llm_tokens // 4,
                    "embedding_tokens": 0,
                    "upstream_requests": 4,
                },
                "judge": {
                    "total_tokens": llm_tokens - (llm_tokens // 2) - (llm_tokens // 4),
                    "logical_total_tokens": llm_tokens - (llm_tokens // 2) - (llm_tokens // 4),
                    "embedding_tokens": 0,
                    "upstream_requests": 4,
                },
                "all_llm": {"total_tokens": llm_tokens, "logical_total_tokens": llm_tokens + 500},
                "all_embedding": {"total_tokens": embed_tokens},
            }
        },
        "5_question_duration_by_stage": {
            "summary": {
                "run_wall_seconds": wall_seconds,
                "by_stage_seconds": {
                    "history_build": {"mean": 10.0, "p50": 10.0, "p90": 12.0, "total": 20.0},
                    "retrieval": {"mean": 0.4, "p50": 0.4, "p90": 0.6, "total": 1.6},
                    "answer": {"mean": 1.5, "p50": 1.4, "p90": 2.0, "total": 6.0},
                    "judge": {"mean": 0.6, "p50": 0.6, "p90": 0.8, "total": 2.4},
                    "query_total": {"mean": 2.5, "p50": 2.4, "p90": 3.2, "total": 10.0},
                },
            }
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {
                "lookups": 100,
                "hits": int(llm_hit_pct),
                "hit_rate_percent": llm_hit_pct,
                "upstream_requests": 100 - int(llm_hit_pct),
                "saved_tokens": 500,
            },
            "embedding_cache": {
                "item_lookups": 200,
                "item_hits": int(embed_hit_pct * 2),
                "item_hit_rate_percent": embed_hit_pct,
                "batch_lookups": 20,
                "fully_cached_batches": 10,
                "batch_full_hit_rate_percent": 50.0,
                "saved_items": int(embed_hit_pct * 2),
            },
        },
    }


def test_task_comparison_uses_selected_order_and_validates_inputs(tmp_path: Path) -> None:
    inputs: list[tuple[str, str, Path]] = []
    last_folder = tmp_path
    last_doc: dict[str, Any] = {}
    for ident, date, score in (("b" * 32, "2026-12-01", 0.0), ("a" * 32, "2026-12-02", 1.0)):
        folder = tmp_path / ident / "run"
        doc = _make_subject_report(
            config_group="console",
            run_date=date,
            selection_key="selected",
            q_outcomes=[
                ("sample", "q1", "single_fact_recall", score, bool(score), "succeeded", "a")
            ],
            llm_tokens=10,
            embed_tokens=5,
            wall_seconds=1.0,
            llm_hit_pct=50.0,
            embed_hit_pct=0.0,
        )
        _write_json(folder / "daily_eval_report.json", doc)
        (folder / "daily_eval_report.html").write_text("report", encoding="utf-8")
        inputs.append((ident, "同名 <任务>", folder))
        last_folder, last_doc = folder, doc

    summary = build_task_comparison(inputs)
    (group,) = summary["selection_groups"]
    baseline, other = group["1_overview"]
    assert [baseline["run_dir"], other["run_dir"]] == [item[0] for item in inputs]
    assert baseline["is_baseline"] is True
    assert other["delta_vs_baseline_percent"] == pytest.approx(100.0)
    assert group["5_question_diffs"]["baseline_loss_count"] == 1

    html = render_daily_summary_html(summary)
    assert "同名 &lt;任务&gt;" in html
    assert "daily-suite-index.md" not in html
    for ident, _, _ in inputs:
        assert f"/reports/{ident}/daily_eval_report.html" in html

    last_doc["1_test_subject"]["selection"]["selection_digest"] = "different"
    _write_json(last_folder / "daily_eval_report.json", last_doc)
    assert build_task_comparison(inputs)["selection_group_count"] == 2

    with pytest.raises(ValueError, match="请选择两个不同的任务"):
        build_task_comparison(inputs[:1] * 2)
    _write_json(last_folder / "daily_eval_report.json", {})
    with pytest.raises(ValueError, match="missing or invalid section"):
        build_task_comparison(inputs)


def test_multi_subject_summary_groups_selection_keys_and_highlights_diffs(tmp_path: Path) -> None:
    reports_root = tmp_path / "reports"
    prev_day = reports_root / "2026-11-29"
    _write_json(
        prev_day / "agent_memory__baseline_top50" / "daily_eval_report.json",
        _make_subject_report(
            run_date="2026-11-29",
            q_outcomes=[
                ("locomo", "q1", "single_fact_recall", 1.0, True, "succeeded", "对"),
                ("locomo", "q2", "temporal_reasoning", 0.0, False, "succeeded", "错"),
                ("beam", "q3", "summarization", 0.5, None, "succeeded", "0.500"),
            ],
            llm_tokens=10000,
            embed_tokens=500,
            wall_seconds=120.0,
        ),
    )
    today = reports_root / "2026-11-30"
    runs_spec = (
        (
            "agent_memory__baseline_top50",
            _make_subject_report(
                q_outcomes=[
                    ("locomo", "q1", "single_fact_recall", 1.0, True, "succeeded", "对"),
                    ("locomo", "q2", "temporal_reasoning", 0.0, False, "succeeded", "错"),
                    ("beam", "q3", "summarization", 0.5, None, "succeeded", "0.500"),
                ],
                llm_tokens=12000,
                embed_tokens=600,
                wall_seconds=110.0,
            ),
        ),
        (
            "resurface__resurface_default_top50",
            _make_subject_report(
                subject_id="resurface",
                subject_name="Resurface",
                subject_type="competitor",
                config_group="resurface_default_top50",
                q_outcomes=[
                    ("locomo", "q1", "single_fact_recall", 1.0, True, "succeeded", "对"),
                    ("locomo", "q2", "temporal_reasoning", 1.0, True, "succeeded", "对"),
                    ("beam", "q3", "summarization", 0.25, None, "succeeded", "0.250"),
                ],
                llm_tokens=4000,
                embed_tokens=600,
                wall_seconds=45.0,
            ),
        ),
        (
            "agent_memory__baseline_top50__smoke",
            _make_subject_report(
                selection_key="local-mini8-v1",
                q_outcomes=[("locomo", "s1", "single_fact_recall", 1.0, True, "succeeded", "对")],
                wall_seconds=15.0,
            ),
        ),
    )
    for folder, rep in runs_spec:
        _write_json(today / folder / "daily_eval_report.json", rep)
        (today / folder / "daily_eval_report.md").write_text("# rep\n", encoding="utf-8")
        (today / folder / "daily_eval_report.html").write_text("<html></html>", encoding="utf-8")

    (today / "broken__run").mkdir(parents=True)
    (today / "broken__run" / "daily_eval_report.json").write_text("{broken", encoding="utf-8")

    summary, paths = generate_daily_summary(
        today, run_date="2026-11-30", generated_at="2026-11-30T06:00:00+08:00"
    )
    assert summary["schema_version"] == DAILY_SUMMARY_SCHEMA_VERSION
    assert summary["report_kind"] == DAILY_SUMMARY_KIND
    assert summary["total_subject_runs"] == 3
    assert summary["selection_group_count"] == 2
    assert summary["skipped_runs"][0]["run_dir"] == "broken__run"

    summary2 = build_daily_summary(
        today, run_date="2026-11-30", generated_at="2026-11-30T06:00:00+08:00"
    )
    assert summary["summary_content_sha256"] == summary2["summary_content_sha256"]

    g_daily, g_smoke = summary["selection_groups"]
    assert g_daily["selection_key"] == "daily-v1"
    assert g_smoke["selection_key"] == "local-mini8-v1"

    ov = {row["subject_id"]: row for row in g_daily["1_overview"]}
    assert ov["agent_memory"]["is_baseline"] is True
    assert ov["agent_memory"]["delta_vs_prev_percent"] == pytest.approx(0.0)
    assert ov["resurface"]["delta_vs_baseline_percent"] == pytest.approx(25.0)
    assert ov["resurface"]["delta_vs_prev_percent"] is None

    diffs = g_daily["5_question_diffs"]
    assert diffs["all_agree_count"] == 1
    assert diffs["baseline_loss_count"] == 1
    assert diffs["baseline_win_count"] == 1
    assert diffs["questions"][0]["query_id"] == "q2"
    assert diffs["questions"][0]["category"] == "baseline_loss"

    for key, fname in zip(
        ("json_path", "markdown_path", "html_path"), SUMMARY_FILENAMES, strict=True
    ):
        out_file = Path(paths[key])
        assert out_file.is_file()
        assert out_file.name == fname
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o644

    md = render_daily_summary_markdown(summary)
    html = render_daily_summary_html(summary)
    assert "基线落后（需关注）" in md
    assert "基线落后（需关注）" in html
    assert "broken__run" in html
    for jargon in ("固定格式报告", "Schema v", "灌历史", "低于基线", "二元", "查库"):
        assert jargon not in md
        assert jargon not in html


def test_resilience_chronological_prev_label_uniqueness_and_duplicate_rank(tmp_path: Path) -> None:
    reports_root = tmp_path / "reports"
    missing_dir = reports_root / "2026-11-99"
    with pytest.raises(FileNotFoundError):
        generate_daily_summary(missing_dir)
    assert not missing_dir.exists()

    prev_day = reports_root / "2026-11-29"
    for folder, started, score_q2 in (
        ("agent_memory__baseline__b_first", "2026-11-29T02:00:00+08:00", 0.0),
        ("agent_memory__baseline__a_rerun", "2026-11-29T05:00:00+08:00", 1.0),
    ):
        rep = _make_subject_report(
            config_group="baseline",
            run_date="2026-11-29",
            q_outcomes=[
                ("ds1", "q1", "famA", 1.0, True, "succeeded", "对"),
                (
                    "ds2",
                    "q1",
                    "famA",
                    score_q2,
                    score_q2 == 1.0,
                    "succeeded",
                    "对" if score_q2 else "错",
                ),
            ],
        )
        rep["1_test_subject"]["started_at"] = started
        rep["1_test_subject"]["selection"]["selection_key"] = None
        _write_json(prev_day / folder / "daily_eval_report.json", rep)

    # Legacy fork and bool planned_questions must be ignored when computing prev baseline
    fork_rep = _make_subject_report(
        config_group="baseline",
        run_date="2026-11-29",
        q_outcomes=[
            ("ds1", "q1", "famA", 0.0, False, "succeeded", "错"),
            ("ds2", "q1", "famA", 0.0, False, "succeeded", "错"),
        ],
    )
    fork_rep["1_test_subject"]["started_at"] = "2026-11-29T08:00:00+08:00"
    fork_rep["1_test_subject"]["repository"] = "https://gitcode.com/alice/agent-memory.git"
    fork_rep["1_test_subject"]["selection"]["selection_key"] = None
    _write_json(prev_day / "agent_memory__baseline__fork" / "daily_eval_report.json", fork_rep)

    today = reports_root / "2026-11-30"
    rep_a = _make_subject_report(
        subject_name="",
        config_group="baseline",
        q_outcomes=[
            ("ds1", "q1", "famA", 1.0, True, "succeeded", "对"),
            ("ds2", "q1", "famA", 0.5, None, "succeeded", "0.500"),
        ],
    )
    rep_a["1_test_subject"]["selection"]["selection_key"] = None
    rep_a["5_question_duration_by_stage"]["summary"] = None
    _write_json(today / "agent_memory__baseline__r1" / "daily_eval_report.json", rep_a)

    rep_b = _make_subject_report(
        subject_name="",
        config_group="baseline",
        q_outcomes=[
            ("ds1", "q1", "famA", 1.0, True, "succeeded", "对"),
            ("ds2", "q1", "famA", None, None, "failed", "未完成(failed)"),
        ],
    )
    rep_b["1_test_subject"]["selection"]["selection_key"] = None
    _write_json(today / "r1" / "daily_eval_report.json", rep_b)

    summary, _ = generate_daily_summary(today, run_date="2026-11-30")
    assert summary["active_subject_runs"] == 1
    assert summary["archived_subject_runs"] == 1
    g = summary["selection_groups"][0]
    assert g["selection_key"] == "unknown"
    assert g["historical_runs"][0]["archive_reason"] == "未完成/部分失败"
    assert g["1_overview"][0]["delta_vs_prev_percent"] == pytest.approx(-25.0)
    assert g["2_accuracy_matrix"]["by_family"][0]["question_count"] == 2

    summary_all = build_daily_summary(today, run_date="2026-11-30", include_all_runs=True)
    assert len(set(summary_all["selection_groups"][0]["subject_labels"])) == 2

    # Duplicate rank gold context + HTML XSS + deduped timestamp
    day2 = reports_root / "2026-12-01"
    ra = _make_subject_report(
        config_group="baseline",
        run_date="2026-12-01",
        q_outcomes=[("ds1", "q1", "famA", 0.0, False, "succeeded", "错")],
    )
    ra["3_question_results_and_accuracy"]["questions"][0]["retrieved_contexts"] = [
        {"rank": 1.0, "is_gold": False, "content": "decoy chunk"},
        {
            "rank": 1.0,
            "is_gold": True,
            "timestamp": "2022-10-25T20:16:00+00:00",
            "content": "[2022-10-25 20:16] assistant: GOLD EVIDENCE TEXT",
        },
    ]
    rb = _make_subject_report(
        subject_id="resurface",
        subject_name="Resurface",
        subject_type="competitor",
        config_group="default",
        run_date="2026-12-01",
        q_outcomes=[("ds1", "q1", "famA", 1.0, True, "succeeded", "对")],
    )
    rb["3_question_results_and_accuracy"]["questions"][0]["model_answer"] = (
        "Final Answer: on **Wednesday, 5 October 2022** <script>x</script>"
    )
    _write_json(day2 / "agent_memory__baseline" / "daily_eval_report.json", ra)
    _write_json(day2 / "resurface__default" / "daily_eval_report.json", rb)

    s_dup = build_daily_summary(day2, run_date="2026-12-01")
    ctxs = s_dup["selection_groups"][0]["5_question_diffs"]["questions"][0]["per_subject"][
        "Agent Memory (baseline)"
    ]["top_contexts"]
    assert len(ctxs) == 2
    assert ctxs[1]["is_gold"] is True
    md_dup = render_daily_summary_markdown(s_dup)
    assert '<a id="g1-s5"></a>' in md_dup
    html_dup = render_daily_summary_html(s_dup)
    assert "<strong>Wednesday, 5 October 2022</strong>" in html_dup
    assert "<script>x</script>" not in html_dup
    assert "<code>2022-10-25T20:16:00+00:00</code>" not in html_dup
