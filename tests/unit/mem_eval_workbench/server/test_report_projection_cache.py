"""Unit tests for stat-keyed suite/task scan caches in report_projection."""

from __future__ import annotations

import json
from pathlib import Path

from mem_eval_workbench.server.services import (
    daily_index,
    daily_live,
    explorer_daily,
    report_projection,
)


def test_load_suite_meta_caches_by_stat_and_invalidates_on_change(tmp_path: Path) -> None:
    day_dir = tmp_path / "2026-12-20"
    meta_path = day_dir / ".console-suite" / "suite.json"
    assert report_projection.load_suite_meta(day_dir) == {}

    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(
        json.dumps({"routine_plan": "daily", "targets": ["agent_memory__baseline_top50"]}),
        encoding="utf-8",
    )
    # pylint: disable=protected-access
    report_projection._parse_suite_meta.cache_clear()
    first = report_projection.load_suite_meta(day_dir)
    assert first == {"routine_plan": "daily", "targets": ["agent_memory__baseline_top50"]}
    first["mutated"] = True
    first["targets"].append("tampered")

    second = report_projection.load_suite_meta(day_dir)
    assert second == {"routine_plan": "daily", "targets": ["agent_memory__baseline_top50"]}
    assert report_projection._parse_suite_meta.cache_info().hits == 1

    meta_path.write_text(
        json.dumps({"routine_plan": "weekly_locomo", "trigger": "manual"}),
        encoding="utf-8",
    )
    updated = report_projection.load_suite_meta(day_dir)
    assert updated["routine_plan"] == "weekly_locomo"
    assert report_projection._parse_suite_meta.cache_info().misses == 2
    # pylint: enable=protected-access


def test_profile_suite_batch_ids_caches_and_tracks_add_edit_delete(tmp_path: Path) -> None:
    task_root = tmp_path / "tasks"
    t1 = task_root / "task_a" / "task.json"
    t2 = task_root / "task_b" / "task.json"
    t1.parent.mkdir(parents=True)
    t2.parent.mkdir(parents=True)
    t1.write_text(
        json.dumps({"trigger_source": "profile_suite", "daily_batch_id": "2026-12-20_01-00-00"}),
        encoding="utf-8",
    )
    t2.write_text(
        json.dumps({"trigger_source": "manual", "daily_batch_id": "2026-12-20_02-00-00"}),
        encoding="utf-8",
    )

    # pylint: disable=protected-access
    report_projection._parse_profile_suite_batch_id.cache_clear()
    assert report_projection.profile_suite_batch_ids(task_root) == {"2026-12-20_01-00-00"}
    assert report_projection.profile_suite_batch_ids(task_root) == {"2026-12-20_01-00-00"}
    assert report_projection._parse_profile_suite_batch_id.cache_info().hits == 2

    t3 = task_root / "task_c" / "task.json"
    t3.parent.mkdir(parents=True)
    t3.write_text(
        json.dumps({"trigger_source": "profile_suite", "daily_batch_id": "2026-12-21_03-00-00"}),
        encoding="utf-8",
    )
    assert report_projection.profile_suite_batch_ids(task_root) == {
        "2026-12-20_01-00-00",
        "2026-12-21_03-00-00",
    }

    t1.unlink()
    assert report_projection.profile_suite_batch_ids(task_root) == {"2026-12-21_03-00-00"}
    # pylint: enable=protected-access


def test_trend_revision_changes_when_html_or_summary_links_appear(tmp_path: Path) -> None:
    day = tmp_path / "2026-12-20"
    run = day / "agent_memory__baseline_top50"
    run.mkdir(parents=True)
    doc = {
        "1_test_subject": {
            "subject_id": "agent_memory",
            "subject_name": "Agent Memory",
            "ref": "mem2.0",
            "selection": {"selection_key": "daily-422-v1"},
            "is_official_main": True,
        },
        "2_config_group": {"config_group": "baseline_top50"},
        "3_question_results_and_accuracy": {
            "overall_accuracy": {
                "planned_questions": 422,
                "succeeded_questions": 422,
                "overall_mean_score_percent": 80.0,
            }
        },
        "4_question_token_usage_by_stage": {"totals_by_stage": {}},
        "6_cache_hit_rate_stats": {},
    }
    (run / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")

    rev0 = daily_index.daily_reports_catalog(tmp_path, official_only=True, include_revision=True)[
        "trend_revision"
    ]
    (run / "daily_eval_report.html").write_text("<html></html>", encoding="utf-8")
    rev1 = daily_index.daily_reports_catalog(tmp_path, official_only=True, include_revision=True)[
        "trend_revision"
    ]
    assert rev1 != rev0

    (day / "daily-summary.html").write_text("<html></html>", encoding="utf-8")
    rev2 = daily_index.daily_reports_catalog(tmp_path, official_only=True, include_revision=True)[
        "trend_revision"
    ]
    assert rev2 != rev1

    (run / "daily_eval_report.md").write_text("# report\n", encoding="utf-8")
    rev3 = daily_index.daily_reports_catalog(tmp_path, official_only=True, include_revision=True)[
        "trend_revision"
    ]
    assert rev3 != rev2


def test_running_target_without_run_spec_matches_queued_identity_and_commit(
    tmp_path: Path,
) -> None:
    batch_dir = tmp_path / "2026-12-23_09-35-03"
    running_dir = batch_dir / "agent_memory__baseline_top50"
    running_dir.mkdir(parents=True)
    meta_dir = batch_dir / ".console-suite"
    meta_dir.mkdir()
    (meta_dir / "resolved-code.json").write_text(
        json.dumps(
            {
                "agent_memory": {
                    "repo_url": "https://gitcode.com/openJiuwen/agent-memory.git",
                    "ref": "mem2.0",
                    "commit": "95d2b08f34f81234567890abcdef",
                }
            }
        ),
        encoding="utf-8",
    )

    running = daily_live.inspect_target_dir(running_dir, suite_active=True, batch_id=batch_dir.name)
    targets = daily_live.merge_planned_queued_targets(
        [running],
        planned_ids=["agent_memory__baseline_top50", "agent_memory__infer_false_keyword_top50"],
        batch_id=batch_dir.name,
    )
    daily_live.apply_resolved_commits_to_targets(targets, daily_live.load_resolved_code(batch_dir))

    assert [t["subject_id"] for t in targets] == ["agent_memory", "agent_memory"]
    assert [t["subject_name"] for t in targets] == ["Agent Memory", "Agent Memory"]
    assert [t["config_group"] for t in targets] == ["baseline_top50", "infer_false_keyword_top50"]
    assert [t["cutoff"] for t in targets] == [50, 50]
    assert [t["commit"] for t in targets] == ["95d2b08f34f8", "95d2b08f34f8"]


def test_explorer_daily_reads_run_status_state_and_fallback_cutoff(tmp_path: Path) -> None:
    run_dir = tmp_path / "2026-12-23" / "agent_memory__baseline_top50"
    (run_dir / "runtime").mkdir(parents=True)
    (run_dir / "runtime" / "run_store.sqlite3").write_bytes(b"sqlite")
    (run_dir / "run-status.json").write_text(
        json.dumps({"state": "interrupted", "completion_reason": "stopped"}),
        encoding="utf-8",
    )

    rows = explorer_daily.daily_catalog_rows(tmp_path, existing_keys=set())
    assert len(rows) == 1
    assert rows[0]["status"] == "interrupted"
    assert rows[0]["cutoff"] == 50


def test_list_daily_runs_omits_historical_log_tail_while_detail_keeps_it(tmp_path: Path) -> None:
    batch_dir = tmp_path / "2026-12-22"
    (batch_dir / "agent_memory__baseline_top50").mkdir(parents=True)
    (batch_dir / "daily-trigger.log").write_text("line-1\nline-2\n", encoding="utf-8")

    listed = daily_index.list_daily_runs(tmp_path)
    assert listed["runs"][0]["log_tail"] == ""

    detail = daily_index.get_daily_run_detail(tmp_path, "2026-12-22")
    assert "line-2" in detail["log_tail"]
