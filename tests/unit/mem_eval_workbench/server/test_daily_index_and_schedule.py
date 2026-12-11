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
    db = tdir / "runtime" / "run_store.sqlite3"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE evaluation_jobs (kind TEXT, status TEXT)")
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
        "history_build": {"total": 1, "succeeded": 1, "running": 0},
        "query_eval": {"total": 2, "succeeded": 1, "running": 0, "pending": 1},
    }

    status = daily_live.get_daily_run_status(reports)
    assert status["active"] is False
    assert status["status"] == "idle"


def test_daily_index_and_live_ui_payload_parity(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    batch_id = "2026-04-12"
    tdir = reports / batch_id / "agent_memory__baseline_top50"
    _write_report(tdir, {"score": 87.5})
    rep_path = tdir / "daily_eval_report.json"
    doc = json.loads(rep_path.read_text(encoding="utf-8"))
    doc["1_test_subject"]["started_at"] = "2026-04-12T01:00:00+08:00"
    doc["1_test_subject"]["finished_at"] = "2026-04-12T01:30:00+08:00"
    doc["6_cache_hit_rate_stats"] = {
        "llm_cache": {"hits": 80, "lookups": 100, "hit_rate_percent": 80.0},
        "embedding_cache": {"item_hits": 45, "item_lookups": 50, "item_hit_rate_percent": 90.0},
    }
    rep_path.write_text(json.dumps(doc), encoding="utf-8")
    (tdir / "daily_eval_report.md").write_text("# Report\n", encoding="utf-8")
    (reports / batch_id / "daily-summary.html").write_text("<html>summary</html>", encoding="utf-8")
    (reports / batch_id / "daily-trigger.log").write_text("line1\nline2\n", encoding="utf-8")
    db = tdir / "runtime" / "run_store.sqlite3"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE evaluation_jobs (kind TEXT, status TEXT)")
        conn.executemany(
            "INSERT INTO evaluation_jobs VALUES (?, ?)",
            [("history_build", "succeeded"), ("query_eval", "succeeded")],
        )
        conn.commit()
    finally:
        conn.close()

    detail = daily_index.get_daily_run_detail(reports, batch_id)
    for key in (
        "total_targets",
        "completed_targets",
        "report_count",
        "summary_url",
        "can_stop",
        "is_formal_daily",
        "primary_score",
        "sut_source",
        "started_at",
        "ended_at",
        "elapsed_seconds",
        "deadline_at",
        "remaining_seconds",
        "cache",
        "log_tail",
    ):
        assert key in detail
    assert detail["total_targets"] == 1
    assert detail["completed_targets"] == 1
    assert detail["report_count"] == 1
    assert detail["summary_url"] == f"/daily-reports/{batch_id}/daily-summary.html"
    assert detail["primary_score"] == 87.5
    assert detail["is_formal_daily"] is True
    assert detail["elapsed_seconds"] == 1800
    assert detail["cache"]["llm"]["hit_rate_percent"] == 80.0
    assert detail["cache"]["embedding"]["hit_rate_percent"] == 90.0
    assert "line2" in detail["log_tail"]
    assert detail["sut_source"]["short_commit"] == "abcdef123456"

    target = detail["targets"][0]
    assert target["subject_name"] == "Agent Memory"
    assert target["state"] == "completed"
    assert target["run_name"] == "agent_memory__baseline_top50"
    assert target["jobs"]["history_build"]["total"] == 1
    assert target["jobs"]["query_eval"]["succeeded"] == 1
    assert target["cache"]["llm"]["hits"] == 80
    assert (
        target["html_url"]
        == f"/daily-reports/{batch_id}/agent_memory__baseline_top50/daily_eval_report.html"
    )
    assert (
        target["json_url"]
        == f"/daily-reports/{batch_id}/agent_memory__baseline_top50/daily_eval_report.json"
    )
    assert (
        target["md_url"]
        == f"/daily-reports/{batch_id}/agent_memory__baseline_top50/daily_eval_report.md"
    )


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
    before = datetime(2026, 4, 9, 1, 0, tzinfo=tz)
    nxt = daily_schedule.compute_next_trigger(saved, now_dt=before)
    assert nxt == "2026-04-09T02:30:00+08:00"

    fired: list[dict] = []

    def fake_trigger(cfg: dict) -> dict:
        fired.append(dict(cfg))
        return {"batch_id": "2026-04-09"}

    assert (
        daily_schedule.check_and_run_scheduled_daily(
            reports, trigger_fn=fake_trigger, now_dt=before
        )
        is None
    )
    # Past misfire_grace_minutes (15m) must NOT fire hours later on server restart.
    too_late = datetime(2026, 4, 9, 10, 19, tzinfo=tz)
    assert (
        daily_schedule.check_and_run_scheduled_daily(
            reports, trigger_fn=fake_trigger, now_dt=too_late
        )
        is None
    )
    assert len(fired) == 0

    within_grace = datetime(2026, 4, 9, 2, 35, tzinfo=tz)
    first = daily_schedule.check_and_run_scheduled_daily(
        reports, trigger_fn=fake_trigger, now_dt=within_grace
    )
    assert first == {"batch_id": "2026-04-09"}
    assert len(fired) == 1
    # Second tick same day must not re-fire.
    assert (
        daily_schedule.check_and_run_scheduled_daily(
            reports, trigger_fn=fake_trigger, now_dt=within_grace
        )
        is None
    )

    # Also verify pre-existing last_triggered_date prevents re-triggering on next day restart.
    sched_path = reports / daily_schedule.SCHEDULE_FILENAME
    raw_sched = json.loads(sched_path.read_text(encoding="utf-8"))
    raw_sched["last_trigger_date"] = ""
    raw_sched["last_triggered_date"] = "2026-04-10"
    sched_path.write_text(json.dumps(raw_sched), encoding="utf-8")
    next_day = datetime(2026, 4, 10, 2, 35, tzinfo=tz)
    assert (
        daily_schedule.check_and_run_scheduled_daily(
            reports, trigger_fn=fake_trigger, now_dt=next_day
        )
        is None
    )

    daily_schedule.sync_schedule_routine_targets(
        reports,
        added_target_id="agent_memory__extra",
        removed_target_id="agent_memory__baseline_top50",
    )
    reloaded = daily_schedule.get_daily_schedule(reports)
    assert reloaded["targets"] == ["agent_memory__extra"]


def test_daily_index_reads_suite_index_failed_status_and_elapsed_timing(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    day = reports / "2026-12-07_00-00-05"
    t1 = day / "agent_memory__baseline_top50"
    t2 = day / "resurface__resurface_default_top50"
    t1.mkdir(parents=True)
    t2.mkdir(parents=True)
    # Report exists on disk but had 0/422 succeeded questions (actual failed run)
    (t1 / "daily_eval_report.json").write_text(
        json.dumps(
            {
                "1_test_subject": {
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "ref": "mem2.0",
                    "commit": "3527a4c951f2",
                },
                "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
                "3_question_results_and_accuracy": {
                    "overall_accuracy": {
                        "planned_questions": 422,
                        "succeeded_questions": 0,
                        "overall_mean_score_percent": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (day / "daily-suite-index.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_date": "2026-12-07_00-00-05",
                "generated_at": "2026-12-07T00:11:10+08:00",
                "target_count": 2,
                "succeeded_targets": 0,
                "failed_targets": 2,
                "reports": [
                    {
                        "target_id": "agent_memory__baseline_top50",
                        "output_dir": "agent_memory__baseline_top50",
                        "status": "failed",
                        "elapsed_seconds": 57.36,
                        "planned_questions": 422,
                        "succeeded_questions": 0,
                    },
                    {
                        "target_id": "resurface__default_top50",
                        "output_dir": "resurface__resurface_default_top50",
                        "status": "failed",
                        "elapsed_seconds": 1.2,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    listing = daily_index.list_daily_runs(reports)
    batches = listing["runs"]
    assert len(batches) == 1
    batch = batches[0]
    assert batch["status"] == "failed"
    assert batch["completed_targets"] == 0
    assert batch["elapsed_seconds"] == 59
    assert all(t["status"] == "failed" for t in batch["targets"])


def test_daily_index_marks_mixed_succeeded_and_failed_targets_as_partial(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    day = reports / "2026-12-05_00-00-13"
    _write_report(day / "agent_memory__baseline_top50", {"score": 56.07, "succeeded": 422})
    _write_report(
        day / "mnemotree__mnemotree_default_top50",
        {"subject_id": "mnemotree", "score": 68.4, "succeeded": 421},
    )
    (day / "daily-suite-index.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_date": "2026-12-05_00-00-13",
                "reports": [
                    {
                        "target_id": "agent_memory__baseline_top50",
                        "output_dir": "agent_memory__baseline_top50",
                        "status": "succeeded",
                        "elapsed_seconds": 120.0,
                    },
                    {
                        "target_id": "mnemotree__default_top50",
                        "output_dir": "mnemotree__mnemotree_default_top50",
                        "status": "failed",
                        "elapsed_seconds": 110.0,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    detail = daily_index.get_daily_run_detail(reports, "2026-12-05_00-00-13")
    assert detail["status"] == "partial"
    assert detail["completed_targets"] == 1
    assert detail["total_targets"] == 2


def test_weekday_and_saturday_schedules_share_targets_and_keep_separate_history(
    tmp_path: Path,
) -> None:
    tz = ZoneInfo("Asia/Shanghai")
    friday = datetime(2026, 12, 11, tzinfo=tz)
    saturday = datetime(2026, 12, 12, tzinfo=tz)
    sunday = datetime(2026, 12, 13, tzinfo=tz)
    cfg = {"enabled": True, "targets": ["baseline"], "trigger_at": "00:00", "deadline_at": "08:00"}
    (tmp_path / daily_schedule.SCHEDULE_FILENAME).write_text(json.dumps(cfg))
    calls = []

    def launch(payload):
        calls.append(payload)
        return {"batch_id": str(len(calls))}

    def tick(at, weekly=False):
        return daily_schedule.check_and_run_scheduled_daily(
            tmp_path, trigger_fn=launch, now_dt=at, weekly=weekly
        )

    assert tick(friday) == {"batch_id": "1"}
    assert tick(friday.replace(hour=20), weekly=True) is None
    friday_night = friday.replace(hour=23, minute=59)
    assert tick(friday_night, weekly=True) is None
    weekly = daily_schedule.get_daily_schedule(tmp_path)["weekly"]
    assert daily_schedule.compute_next_trigger(
        weekly, now_dt=friday_night, weekdays=daily_schedule.SATURDAY
    ) == saturday.isoformat(timespec="seconds")
    assert tick(saturday) is None
    assert tick(saturday, weekly=True) == {"batch_id": "2"}
    assert tick(saturday, weekly=True) is None
    assert tick(sunday) is None
    assert tick(sunday, weekly=True) is None
    assert [c["trigger_source"] for c in calls] == ["daily_schedule", "weekly_schedule"]
    assert calls[1]["sampling_preset"] == "locomo_refined_full"
    assert calls[1]["targets"] == ["baseline"]
    assert calls[1]["is_official_main"] is False
    assert calls[1]["deadline_at"] == ""
    saved = daily_schedule.get_daily_schedule(tmp_path)
    assert saved["last_batch_id"] == "1"
    assert saved["weekly"]["last_batch_id"] == "2"
    assert daily_schedule.compute_next_trigger(saved, now_dt=friday) == "2026-12-14T00:00:00+08:00"
    assert (
        daily_schedule.compute_next_trigger(
            saved["weekly"], now_dt=saturday, weekdays=daily_schedule.SATURDAY
        )
        == "2026-12-19T00:00:00+08:00"
    )
