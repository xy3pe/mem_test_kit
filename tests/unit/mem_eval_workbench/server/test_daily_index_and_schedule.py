"""Unit tests for daily_index, daily_live, and daily_schedule services."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from mem_eval_workbench.server.services import daily_index, daily_live, daily_schedule


def _write_report(run_dir: Path, overrides: dict | None = None) -> None:
    opts = {
        "subject_id": "agent_memory",
        "config_group": "baseline_top50",
        "score": 82.5,
        "planned": 422,
        "succeeded": 422,
        "cutoff": 50,
        "repo": "https://gitcode.com/openJiuwen/agent-memory.git",
        "ref": "mem2.0",
        **(overrides or {}),
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 2,
        "1_test_subject": {
            "subject_id": opts["subject_id"],
            "subject_name": "Agent Memory",
            "repository": opts["repo"],
            "ref": opts["ref"],
            "commit": "abcdef1234567890",
            "selection": {"selection_key": "daily-422-v1"},
        },
        "2_config_group": {
            "config_group": opts["config_group"],
            "primary_cutoff": opts["cutoff"],
            "cutoffs": [opts["cutoff"]],
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": opts["cutoff"],
            "overall_accuracy": {
                "overall_mean_score_percent": opts["score"],
                "planned_questions": opts["planned"],
                "succeeded_questions": opts["succeeded"],
            },
            "questions": [],
        },
        "4_question_token_usage_by_stage": {"totals_by_stage": {}},
        "5_question_duration_by_stage": {"latency_profile": {}},
    }
    (run_dir / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")
    (run_dir / "daily_eval_report.html").write_text("<html><head></head><body>ok</body></html>")


def test_daily_reports_catalog_official_filter_and_baseline_match(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    _write_report(reports / "2026-04-10" / "agent_memory__baseline_top50", {"score": 88.0})
    _write_report(
        reports / "2026-04-11" / "agent_memory__smoke",
        {
            "planned": 8,
            "succeeded": 8,
            "ref": "feat/dev",
            "repo": "https://gitcode.com/fork/agent-memory.git",
        },
    )

    all_cat = daily_index.daily_reports_catalog(reports, official_only=False)
    assert all_cat["available"] is True
    assert len(all_cat["days"]) == 2

    official_cat = daily_index.daily_reports_catalog(reports, official_only=True)
    assert len(official_cat["days"]) == 1
    assert official_cat["days"][0]["date"] == "2026-04-10"

    task_dir = tmp_path / "task1"
    _write_report(task_dir / "run", {"score": 89.0, "planned": 422, "succeeded": 422, "cutoff": 50})
    matched = daily_index.match_daily_baseline(
        task_dir,
        {
            "id": "a" * 32,
            "has_report": True,
            "config": {"cutoff": 50, "subject_id": "agent_memory"},
        },
        official_cat,
    )
    assert matched is not None
    assert matched["date"] == "2026-04-10"
    assert (
        matched["diff_url"]
        == f"/task-vs-daily-diff/{'a' * 32}/2026-04-10/agent_memory__baseline_top50"
    )


def test_resolve_diff_cutoff_auto_and_explicit(tmp_path: Path) -> None:
    d1, d2 = tmp_path / "r1", tmp_path / "r2"
    _write_report(d1, {"cutoff": 50})
    _write_report(d2, {"cutoff": 10})
    assert daily_index.resolve_diff_cutoff(d1, d2, "10") == 10
    with pytest.raises(ValueError, match="cutoff"):
        daily_index.resolve_diff_cutoff(d1, d2, "abc")


def test_daily_live_sqlite_job_progress_and_status(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    tdir = reports / "2026-04-12" / "agent_memory__baseline_top50"
    tdir.mkdir(parents=True)
    db = tdir / "run-store.sqlite3"
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE evaluation_jobs (job_kind TEXT, status TEXT)")
        conn.executemany(
            "INSERT INTO evaluation_jobs VALUES (?, ?)",
            [
                ("history_build", "succeeded"),
                ("query_eval", "succeeded"),
                ("query_eval", "pending"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    progress = daily_live.read_job_progress(tdir)
    assert progress == {
        "history_build": {"succeeded": 1},
        "query_eval": {"succeeded": 1, "pending": 1},
    }

    status = daily_live.get_daily_run_status(reports)
    assert status["active"] is False
    assert status["status"] == "idle"


def test_daily_schedule_crud_next_trigger_and_once_per_day_tick(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    targets = [{"id": "agent_memory__baseline_top50", "enabled": True}]
    saved = daily_schedule.save_daily_schedule(
        reports,
        {
            "enabled": True,
            "trigger_at": "02:30",
            "deadline_at": "08:00",
            "targets": ["agent_memory__baseline_top50"],
            "sampling_preset": "daily_422",
            "sut_mode": "branch",
        },
        available_targets=targets,
    )
    assert saved["enabled"] is True
    assert saved["next_trigger_at"] is not None

    tz = ZoneInfo("Asia/Shanghai")
    before = datetime(2026, 4, 12, 1, 0, tzinfo=tz)
    nxt = daily_schedule.compute_next_trigger(saved, now_dt=before)
    assert nxt == "2026-04-12T02:30:00+08:00"

    fired: list[dict] = []

    def fake_trigger(cfg: dict) -> dict:
        fired.append(dict(cfg))
        return {"batch_id": "2026-04-12"}

    assert (
        daily_schedule.check_and_run_scheduled_daily(
            reports, trigger_fn=fake_trigger, now_dt=before
        )
        is None
    )
    after = datetime(2026, 4, 12, 3, 0, tzinfo=tz)
    first = daily_schedule.check_and_run_scheduled_daily(
        reports, trigger_fn=fake_trigger, now_dt=after
    )
    assert first == {"batch_id": "2026-04-12"}
    assert len(fired) == 1
    # Second tick same day must not re-fire.
    assert (
        daily_schedule.check_and_run_scheduled_daily(reports, trigger_fn=fake_trigger, now_dt=after)
        is None
    )

    daily_schedule.sync_schedule_routine_targets(
        reports,
        added_target_id="agent_memory__extra",
        removed_target_id="agent_memory__baseline_top50",
    )
    reloaded = daily_schedule.get_daily_schedule(reports)
    assert reloaded["targets"] == ["agent_memory__extra"]
