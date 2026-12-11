"""Unit tests for centralized read-only reporting schema migrations and classifiers."""

from __future__ import annotations

import pytest

from mem_eval_workbench.reporting.migrations import (
    DAILY_REPORT_SCHEMA_VERSION,
    DAILY_SUMMARY_SCHEMA_VERSION,
    DAILY_TREND_SCHEMA_VERSION,
    is_report_official_main,
    is_smoke_run,
    normalize_daily_report,
    normalize_daily_summary,
    normalize_daily_trend,
)


def test_normalize_daily_report_backfills_schema_version_and_legacy_cutoff() -> None:
    legacy = {
        "1_test_subject": {"subject_id": "agent_memory"},
        "2_config_group": {"config_group": "baseline"},
        "3_question_results_and_accuracy": {
            "primary_cutoff": 50,
            "questions": [
                {"source_id": "locomo", "query_id": "q1", "cutoff": 50, "score": 1.0},
                {"source_id": "locomo", "query_id": "q2", "top_k": 20, "score": 0.0},
            ],
        },
        "4_question_token_usage_by_stage": {
            "questions": [{"source_id": "locomo", "query_id": "q1", "cutoff": 50}]
        },
        "5_question_duration_by_stage": {
            "questions": [{"source_id": "locomo", "query_id": "q1", "cutoff": 50}]
        },
        "6_cache_hit_rate_stats": {},
    }
    norm = normalize_daily_report(legacy)
    assert norm["schema_version"] == DAILY_REPORT_SCHEMA_VERSION
    assert norm["3_question_results_and_accuracy"]["questions"][0]["top_k"] == 50
    assert norm["3_question_results_and_accuracy"]["questions"][1]["top_k"] == 20
    assert norm["4_question_token_usage_by_stage"]["questions"][0]["top_k"] == 50
    assert norm["5_question_duration_by_stage"]["questions"][0]["top_k"] == 50
    # Must not mutate caller input
    assert "schema_version" not in legacy
    assert "top_k" not in legacy["3_question_results_and_accuracy"]["questions"][0]


def test_normalize_daily_summary_backfills_active_and_archived_counts() -> None:
    legacy_summary = {
        "run_date": "2026-12-01",
        "total_subject_runs": 4,
        "selection_groups": [],
    }
    norm = normalize_daily_summary(legacy_summary)
    assert norm["schema_version"] == DAILY_SUMMARY_SCHEMA_VERSION
    assert norm["active_subject_runs"] == 4
    assert norm["archived_subject_runs"] == 0
    assert norm["skipped_runs"] == []

    # Respects explicit active_subject_runs
    explicit = {"total_subject_runs": 5, "active_subject_runs": 3}
    norm2 = normalize_daily_summary(explicit)
    assert norm2["active_subject_runs"] == 3
    assert norm2["archived_subject_runs"] == 2


def test_normalize_daily_trend_backfills_primary_rows_from_legacy_rows() -> None:
    legacy_trend = {
        "generated_at": "2026-12-02T08:00:00+08:00",
        "rows": [
            {"run_date": "2026-12-01", "is_primary_daily_run": True},
            {"run_date": "2026-12-01", "is_primary_daily_run": False},
        ],
    }
    norm = normalize_daily_trend(legacy_trend)
    assert norm["schema_version"] == DAILY_TREND_SCHEMA_VERSION
    assert len(norm["primary_rows"]) == 1
    assert len(norm["archived_rows"]) == 1
    assert norm["primary_report_count"] == 1
    assert norm["archived_report_count"] == 1


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ({"subject_id": "agent_memory", "is_official_main": True}, True),
        ({"subject_id": "agent_memory", "is_official_main": False}, False),
        ({"subject_id": "agent_memory", "is_custom_branch": True}, False),
        (
            {
                "subject_id": "agent_memory",
                "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                "ref": "mem2.0",
            },
            True,
        ),
        (
            {
                "subject_id": "agent_memory",
                "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                "ref": "main",
            },
            False,
        ),
        (
            {
                "subject_id": "agent_memory",
                "repository": "https://gitcode.com/alice/agent-memory.git",
            },
            False,
        ),
        ({"subject_id": "agent_memory", "sut_branch": "feat/new-index"}, False),
        ({"subject_id": "agent_memory", "sut_mr": "!123"}, False),
        ({"subject_id": "resurface", "repository": "https://example.com/resurface.git"}, True),
    ],
)
def test_is_report_official_main_variants(subject: dict[str, object], expected: bool) -> None:
    assert is_report_official_main(subject) is expected


@pytest.mark.parametrize(
    ("sel_key", "run_dir", "planned", "expected"),
    [
        ("local-mini8-v1", "agent_memory__baseline", 8, True),
        ("daily-v1", "agent_memory__baseline__smoke", 422, True),
        ("daily-v1", "agent_memory__baseline", 10, False),
        ("custom-8", "agent_memory__baseline", 8, True),
        ("daily-422", "agent_memory__baseline", 422, False),
    ],
)
def test_is_smoke_run_variants(sel_key: str, run_dir: str, planned: int, expected: bool) -> None:
    assert (
        is_smoke_run(
            selection_key=sel_key,
            run_dir_name=run_dir,
            planned_questions=planned,
        )
        is expected
    )
