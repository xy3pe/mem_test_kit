"""Unit tests for the v2 6-section single-subject daily report engine."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
import yaml

from mem_eval.common.hashing import canonical_sha256
from mem_eval.storage.profile_yaml import freeze
from mem_eval_workbench.reporting.config_view import CONFIG_FILENAME, build_config_snapshot
from mem_eval_workbench.reporting.daily_report import (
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


def _sample_run_data(
    *, cutoffs: tuple[int, ...] = (50,), primary_cutoff: int = 50
) -> SubjectRunData:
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
            question="Where does Alice live? <script>x()</script>",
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
    events: list[TelemetryEvent] = [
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
                "usage": {"prompt_tokens": 800, "completion_tokens": 200, "total_tokens": 1000},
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
                "usage": {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600},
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
    outcomes: list[CutoffOutcome] = []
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
            "embedding": {"model": "bge-m3:567m", "dimensions": 1024, "digest": "digest-1"},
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


def test_fixed_six_sections_and_exact_reconciliation() -> None:
    data = _sample_run_data()
    report = build_daily_report(data, generated_at="2026-11-30T02:05:00+08:00")
    assert report["schema_version"] == DAILY_REPORT_SCHEMA_VERSION
    assert report["report_kind"] == DAILY_REPORT_KIND
    for key in (
        "1_test_subject",
        "2_config_group",
        "3_question_results_and_accuracy",
        "4_question_token_usage_by_stage",
        "5_question_duration_by_stage",
        "6_cache_hit_rate_stats",
    ):
        assert key in report

    report2 = build_daily_report(data, generated_at="2026-11-30T02:05:00+08:00")
    assert report["report_content_sha256"] == report2["report_content_sha256"]

    acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
    assert acc["planned_questions"] == 3
    assert acc["succeeded_questions"] == 3
    assert acc["overall_mean_score"] == pytest.approx(0.5)
    assert acc["binary_correct"] == 1
    assert acc["binary_total"] == 2
    assert acc["binary_accuracy"] == pytest.approx(0.5)
    assert acc["continuous_mean_score"] == pytest.approx(0.5)

    q3 = next(
        r for r in report["3_question_results_and_accuracy"]["questions"] if r["query_id"] == "q3"
    )
    assert "123-45-6789" not in q3["question"]
    assert "sk-secret12345678" not in q3["model_answer"]

    s4 = report["4_question_token_usage_by_stage"]
    total_llm = s4["totals_by_stage"]["all_llm"]["total_tokens"]
    assert total_llm == 2840
    assert sum(r["allocated_llm_total_tokens"] for r in s4["questions"]) == pytest.approx(
        total_llm, abs=0.05
    )
    total_logical = s4["totals_by_stage"]["all_llm"]["logical_total_tokens"]
    assert total_logical == 3350
    assert sum(r["allocated_llm_logical_total_tokens"] for r in s4["questions"]) == pytest.approx(
        total_logical, abs=0.05
    )
    total_emb = s4["totals_by_stage"]["all_embedding"]["total_tokens"]
    assert total_emb == 140
    assert sum(r["allocated_embedding_tokens"] for r in s4["questions"]) == pytest.approx(
        total_emb, abs=0.05
    )

    q1_tok = next(r for r in s4["questions"] if r["query_id"] == "q1")
    assert q1_tok["history_shared_by"] == 2
    assert q1_tok["stages"]["history_build_allocated"]["total_tokens"] == pytest.approx(500.0)
    assert q1_tok["stages"]["judge"]["logical_total_tokens"] == 110

    s5 = report["5_question_duration_by_stage"]
    q1_dur = next(r for r in s5["questions"] if r["query_id"] == "q1")
    assert q1_dur["stages_seconds"]["history_build_allocated"] == pytest.approx(10.0)
    assert q1_dur["query_total_seconds"] == pytest.approx(2.1)
    assert q1_dur["allocated_total_seconds"] == pytest.approx(12.1)

    s6 = report["6_cache_hit_rate_stats"]
    assert s6["llm_cache"]["lookups"] == 9
    assert s6["llm_cache"]["hits"] == 2
    assert s6["llm_cache"]["saved_tokens"] == 510
    assert s6["embedding_cache"]["item_lookups"] == 9
    assert s6["embedding_cache"]["item_hits"] == 6
    assert s6["embedding_cache"]["batch_full_hit_rate_percent"] == pytest.approx(50.0)


def test_multi_cutoff_render_xss_console_and_write_permissions(tmp_path: Path) -> None:
    data = _sample_run_data(cutoffs=(10, 50), primary_cutoff=50)
    report = build_daily_report(data, generated_at="2026-11-30T02:05:00+08:00")
    s4 = report["4_question_token_usage_by_stage"]
    assert sum(r["allocated_llm_total_tokens"] for r in s4["questions"]) == pytest.approx(
        s4["totals_by_stage"]["all_llm"]["total_tokens"], abs=0.05
    )
    assert len(report["3_question_results_and_accuracy"]["overall_accuracy"]["by_cutoff"]) == 2

    md = render_daily_report_markdown(report)
    html = render_daily_report_html(report)
    assert "<script>x()</script>" not in html
    assert "&lt;script&gt;x()&lt;/script&gt;" in html
    for heading in (
        "1. 测试对象",
        "2. 配置组",
        "3. 每道题的结果与总正确率",
        "4. 每道题的 Token 消耗（分阶段）",
        "5. 每道题的执行时间（分阶段）",
        "6. LLM 缓存与 Embedding 缓存命中率统计",
    ):
        assert heading in md
        assert heading in html
    for jargon in ("固定格式报告", "Schema v", "灌历史", "二元", "查库", "主档"):
        assert jargon not in md
        assert jargon not in html

    console_report = {
        **report,
        "2_config_group": {
            **report["2_config_group"],
            "config_group": "console",
            "description": "本地任务控制台",
        },
    }
    console_html = render_daily_report_html(console_report)
    assert 'href="/#/tasks"' in console_html
    assert 'href="../../daily-trend.html"' not in console_html

    paths = write_daily_report(report, tmp_path)
    for key in ("json_path", "markdown_path", "html_path", "config_path"):
        out_file = Path(paths[key])
        assert out_file.is_file()
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o644
    loaded = json.loads(Path(paths["json_path"]).read_text(encoding="utf-8"))
    assert loaded["report_content_sha256"] == report["report_content_sha256"]


def test_upstream_only_stage_latencies_exclude_cache_hits() -> None:
    report = build_daily_report(_sample_run_data(), generated_at="2026-11-30T02:05:00+08:00")
    s5 = report["5_question_duration_by_stage"]
    upstream = s5["summary"]["upstream_only_by_stage_seconds"]
    assert upstream["answer"]["wall_sample_count"] == 3
    assert upstream["answer"]["upstream_sample_count"] == 3
    assert upstream["answer"]["cache_hit_rate_percent"] == pytest.approx(0.0)
    assert upstream["judge"]["wall_sample_count"] == 3
    assert upstream["judge"]["upstream_sample_count"] == 2
    assert upstream["judge"]["cache_hit_rate_percent"] == pytest.approx(33.33, abs=0.01)
    assert upstream["judge"]["mean"] == pytest.approx(0.8, abs=1e-4)
    assert s5["summary"]["by_stage_seconds"]["judge"]["mean"] == pytest.approx(0.7, abs=1e-4)
    lp_up = s5["latency_profile"]["llm_upstream"]
    assert lp_up["answer_cold_count"] == 3
    assert lp_up["judge_cold_count"] == 2
    assert lp_up["judge_warm_count"] == 1


def test_config_snapshot_integrity_partial_and_sdk_tamper_detection(tmp_path: Path) -> None:
    # 1. Frozen YAML snapshot + tamper check
    snap_dir = tmp_path / "frozen"
    snap_dir.mkdir()
    document = {"llm": {"archived": {"target": "openai", "params": {"model": "</script><bad>"}}}}
    ref = freeze(snap_dir, "冻结时的名称", document)
    report = build_daily_report(_sample_run_data())
    report["2_config_group"]["profile_metadata"] = {"config_snapshot": ref}
    paths = write_daily_report(report, snap_dir)
    detail = Path(paths["config_path"]).read_text(encoding="utf-8")
    payload = json.loads(detail.split('id="snapshot-data">', 1)[1].split("</script>", 1)[0])
    assert payload["record"]["native_config"] == document
    assert payload["record"]["name"] == "冻结时的名称"
    assert 'data-nav="config"' in detail
    assert "</script><bad>" not in detail
    assert 'rel="noopener noreferrer">冻结时的名称</a>' in Path(paths["html_path"]).read_text(
        encoding="utf-8"
    )
    (snap_dir / ref["file"]).write_text("globals: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="校验失败"):
        write_daily_report(report, snap_dir)

    # 2. Partial fallback reconstruction when no frozen snapshot exists
    partial_dir = tmp_path / "partial"
    partial_report = build_daily_report(_sample_run_data())
    partial_report["2_config_group"]["system_params"]["canonical_profile"] = {
        "overrides": {"example.key": "<script>unsafe()</script>"}
    }
    p_paths = write_daily_report(partial_report, partial_dir)
    p_detail = (partial_dir / CONFIG_FILENAME).read_text(encoding="utf-8")
    assert "<script>unsafe()" not in p_detail
    p_payload = json.loads(p_detail.split('id="snapshot-data">', 1)[1].split("</script>", 1)[0])
    assert p_payload["partial"] is True
    assert yaml.safe_load(p_payload["yaml"]) == p_payload["record"]["native_config"]
    assert Path(p_paths["config_path"]).is_file()

    # 3. Legacy sdk-profile.json verification and tamper detection
    sdk_run_dir = tmp_path / "task-1" / "run"
    sdk_run_dir.mkdir(parents=True)
    public = {"profile": {"globals": {"add_infer": True}}, "bindings": {"prefix": "secret"}}
    sdk_path = sdk_run_dir.parent / "sdk-profile.json"
    sdk_path.write_text(json.dumps(public), encoding="utf-8")
    sdk_report = build_daily_report(_sample_run_data())
    sdk_report["2_config_group"]["system_params"]["sdk_profile_digest"] = canonical_sha256(public)
    snap = build_config_snapshot(sdk_report, sdk_run_dir)
    assert snap["record"]["native_config"] == {"globals": {"add_infer": True}}
    assert "secret" not in snap["yaml"]
    public["bindings"] = {}
    sdk_path.write_text(json.dumps(public), encoding="utf-8")
    with pytest.raises(ValueError, match="校验失败"):
        build_config_snapshot(sdk_report, sdk_run_dir)
