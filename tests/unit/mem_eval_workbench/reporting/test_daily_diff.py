"""Unit tests for paired question-level diff and regression gate."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.reporting.diff import (
    DAILY_DIFF_SCHEMA_VERSION,
    build_regression_webhook_payload,
    diff_runs,
    render_daily_diff_html,
    render_daily_diff_markdown,
    write_daily_diff,
)


def _make_report_doc(
    *,
    run_date: str,
    commit: str,
    questions: list[dict[str, Any]],
    **opts: Any,
) -> dict[str, Any]:
    primary_cutoff: int = int(opts.get("primary_cutoff", 50))
    planned: int | None = opts.get("planned")
    completion_reason: str = str(opts.get("completion_reason", ""))
    config_group: str = str(opts.get("config_group", "baseline_top50"))
    succeeded = [q for q in questions if q.get("status") == "succeeded"]
    mean_score = (
        round(sum(float(q.get("score") or 0.0) for q in succeeded) * 100.0 / len(succeeded), 2)
        if succeeded
        else 0.0
    )
    subject: dict[str, Any] = {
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
            "llm": {"model": "deepseek-v3.2"},
            "judge_llm": {"model": "deepseek-v3.2"},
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
        "5_question_duration_by_stage": {"stage_summary_seconds": {}, "questions": []},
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
    **opts: Any,
) -> dict[str, Any]:
    status: str = str(opts.get("status", "succeeded"))
    family: str = str(opts.get("family", "single_fact_recall"))
    top_k: int = int(opts.get("top_k", 50))
    use_legacy_cutoff_key: bool = bool(opts.get("use_legacy_cutoff_key", False))
    row: dict[str, Any] = {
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
    row["cutoff" if use_legacy_cutoff_key else "top_k"] = top_k
    return row


def test_paired_intersection_isolates_timeboxed_unpaired_and_triggers_gate(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "2026-12-01" / "agent_memory__baseline_top50"
    head_dir = tmp_path / "2026-12-02" / "agent_memory__feature_top50"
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
    head_doc = _make_report_doc(
        run_date="2026-12-02",
        commit="cccc2222dddd",
        config_group="feature_top50",
        questions=[
            _make_q(
                "halumem", "q1|pipe\nline", score=0.0, passed=False, diag_code="retrieval_miss"
            ),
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
    head_doc["2_config_group"]["judge_llm"] = {"model": "gpt-4o-judge"}
    (base_dir / "daily_eval_report.json").write_text(json.dumps(base_doc), encoding="utf-8")
    (head_dir / "daily_eval_report.json").write_text(json.dumps(head_doc), encoding="utf-8")

    diff_doc = diff_runs(base_dir, head_dir, max_score_drop_pct=2.0, max_regressed_count=1)
    assert diff_doc["schema_version"] == DAILY_DIFF_SCHEMA_VERSION
    summary = diff_doc["paired_summary"]
    assert summary["paired_count"] == 3
    assert summary["unpaired_base_only_count"] == 1
    assert summary["regressed_count"] == 2
    assert summary["improved_count"] == 1
    assert summary["delta_mean_score_percent"] == pytest.approx(-33.33, abs=0.1)
    assert diff_doc["config_diff"]["judge_changed"] is True

    ds_names = {row["source_id"]: row["dataset_name"] for row in diff_doc["by_dataset"]}
    assert ds_names["halumem"] == "HaluMem"
    assert ds_names["perltqa_zh"] == "PerLTQA 中文"

    transitions = {
        (t["from_code"], t["to_code"]): t["count"] for t in diff_doc["root_cause_transitions"]
    }
    assert transitions[("passed", "retrieval_miss")] == 1
    assert transitions[("passed", "extraction_loss")] == 1
    assert transitions[("answer_reasoning_error", "passed")] == 1

    gate = diff_doc["regression_gate"]
    assert gate["passed"] is False
    assert gate["triggered"] is True
    assert len(gate["triggered_rules"]) >= 2

    webhook = build_regression_webhook_payload(diff_doc)
    assert webhook["event"] == "daily_evaluation_regression_alert"
    assert len(webhook["top_regressions"]) == 2

    md_text = render_daily_diff_markdown(diff_doc)
    assert "q1\\|pipe line" in md_text
    assert "单边/未完成题目隔离清单" in md_text
    assert "| 仅 Base 完成 | `q4` | BEAM | succeeded | missing |" in md_text

    out_dir = tmp_path / "diff-out"
    out_dir.mkdir(mode=0o700)
    paths = write_daily_diff(diff_doc, out_dir)
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o755
    for key in ("json_path", "markdown_path", "html_path"):
        out_file = Path(paths[key])
        assert out_file.is_file()
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o644
    html_text = Path(paths["html_path"]).read_text(encoding="utf-8")
    assert "https://cdn" not in html_text
    assert 'id="diff-ds"' in html_text
    assert "Base 独有 1" in html_text
    assert [item["query_id"] for item in diff_doc["unpaired"]["base_only"]] == ["q4"]


def test_cutoff_compat_zero_paired_gate_and_threshold_validation(tmp_path: Path) -> None:
    base_dir, head_dir = tmp_path / "base", tmp_path / "head"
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
                use_legacy_cutoff_key=True,
            )
        ],
    )
    head_doc = _make_report_doc(
        run_date="2026-12-02",
        commit="bbbb",
        questions=[_make_q("locomo_refined", "q1", score=1.0, passed=True, diag_code="passed")],
    )
    (base_dir / "daily_eval_report.json").write_text(json.dumps(base_doc), encoding="utf-8")
    (head_dir / "daily_eval_report.json").write_text(json.dumps(head_doc), encoding="utf-8")

    d_ok = diff_runs(base_dir, head_dir, cutoff=50)
    assert d_ok["paired_summary"]["paired_count"] == 1
    assert d_ok["regression_gate"]["passed"] is True

    d_empty = diff_runs(base_dir, head_dir, cutoff=200)
    assert d_empty["paired_summary"]["paired_count"] == 0
    assert d_empty["regression_gate"]["passed"] is False
    assert d_empty["regression_gate"]["triggered_rules"][0]["rule"] == "no_paired_questions"

    for bad_kwargs in (
        {"max_score_drop_pct": float("nan")},
        {"max_score_drop_pct": -1.0},
        {"max_regressed_count": -1},
        {"max_regressed_count": True},
        {"max_root_cause_spike": -2},
    ):
        with pytest.raises(ValueError):
            diff_runs(base_dir, head_dir, **bad_kwargs)


def test_cross_cutoff_mismatch_negative_badge_deterministic_sha_and_nan(tmp_path: Path) -> None:
    top50_dir, top20_dir = tmp_path / "top50", tmp_path / "top20"
    empty_a, empty_b = tmp_path / "empty_a", tmp_path / "empty_b"
    for d in (top50_dir, top20_dir, empty_a, empty_b):
        d.mkdir()

    doc50 = _make_report_doc(
        run_date="2026-12-01",
        commit="a1",
        primary_cutoff=50,
        questions=[
            _make_q("locomo_refined", "q1", score=-0.333, passed=False, diag_code="retrieval_miss")
        ],
    )
    doc50["1_test_subject"]["total_wall_seconds"] = float("nan")
    doc20 = _make_report_doc(
        run_date="2026-12-02",
        commit="b2",
        primary_cutoff=20,
        questions=[
            _make_q("locomo_refined", "q1", score=1.0, passed=True, diag_code="passed", top_k=20)
        ],
    )
    (top50_dir / "daily_eval_report.json").write_text(json.dumps(doc50), encoding="utf-8")
    (top20_dir / "daily_eval_report.json").write_text(json.dumps(doc20), encoding="utf-8")

    with pytest.raises(ValueError):
        diff_runs(top50_dir, top20_dir)

    d1 = diff_runs(top50_dir, top50_dir)
    d2 = diff_runs(top50_dir, top50_dir)
    assert d1["diff_content_sha256"] == d2["diff_content_sha256"]
    assert d1["base"]["total_wall_seconds"] is None

    paths = write_daily_diff(d1, tmp_path / "neg-out")
    assert "NaN" not in Path(paths["json_path"]).read_text(encoding="utf-8")
    assert "负分 -0.333" in Path(paths["html_path"]).read_text(encoding="utf-8")

    empty_doc = _make_report_doc(run_date="2026-12-01", commit="e1", questions=[], planned=0)
    (empty_a / "daily_eval_report.json").write_text(json.dumps(empty_doc), encoding="utf-8")
    (empty_b / "daily_eval_report.json").write_text(json.dumps(empty_doc), encoding="utf-8")
    d_zero = diff_runs(empty_a, empty_b)
    assert d_zero["regression_gate"]["passed"] is False
    assert d_zero["regression_gate"]["triggered_rules"][0]["rule"] == "no_paired_questions"


def test_cache_contamination_warning_and_both_cold_e2e_filtering(tmp_path: Path) -> None:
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
    base_doc["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"] = 0.0
    head_doc["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"] = 82.5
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
    base_path, head_path = tmp_path / "base.json", tmp_path / "head.json"
    base_path.write_text(json.dumps(base_doc), encoding="utf-8")
    head_path.write_text(json.dumps(head_doc), encoding="utf-8")

    diff_doc = diff_runs(base_path, head_path)
    cache_cmp = diff_doc["latency_comparison"]["cache_comparability"]
    assert cache_cmp["comparable"] is False
    assert cache_cmp["status"] == "not_comparable_due_to_cache"
    assert set(cache_cmp["warnings"]) == {
        "cache_hit_rate_nonzero",
        "cache_hit_rate_diff_exceeds_5pct",
    }
    assert "not_comparable_due_to_cache" in render_daily_diff_markdown(diff_doc)
    diff_html = render_daily_diff_html(diff_doc)
    assert "not_comparable_due_to_cache" in diff_html
    assert 'class="warn-banner"' in diff_html

    cold_e2e = diff_doc["latency_comparison"]["user_e2e_paired_both_cold_seconds"]
    assert cold_e2e["paired_count"] == 1
    assert cold_e2e["base"]["p50"] == pytest.approx(3.0)
    assert cold_e2e["head"]["p50"] == pytest.approx(3.2)

    head_doc["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"] = 0.0
    head_path.write_text(json.dumps(head_doc), encoding="utf-8")
    clean = diff_runs(base_path, head_path)
    assert clean["latency_comparison"]["cache_comparability"]["comparable"] is True
    assert "not_comparable_due_to_cache" not in render_daily_diff_html(clean)
