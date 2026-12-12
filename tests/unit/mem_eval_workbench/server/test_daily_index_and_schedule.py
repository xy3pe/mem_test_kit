"""Unit tests for daily_index, daily_live, and routine_plans services."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import daily_index, daily_live, routine_plans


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


def test_catalog_configuration_order_is_independent_of_directory_names(tmp_path: Path) -> None:
    groups = [
        "baseline_top50",
        "infer_false_keyword_top50",
        "resurface_default_top50",
        "mnemotree_default_top50",
        "custom",
    ]
    for index, group in enumerate(reversed(groups)):
        _write_report(tmp_path / "2026-12-12" / f"run_{index}", {"config_group": group})
    original = daily_index.daily_reports_catalog(tmp_path)["days"][0]["runs"]
    assert [run["config_group"] for run in original] == list(reversed(groups))
    daily = daily_index.daily_reports_catalog(tmp_path, official_only=True)["days"][0]["runs"]
    assert [run["config_group"] for run in daily] == groups
    suite = tmp_path / "2026-12-12" / ".console-suite"
    suite.mkdir()
    (suite / "suite.json").write_text('{"routine_plan":"weekly_locomo"}', encoding="utf-8")
    weekly = daily_index.daily_reports_catalog(tmp_path, weekly_only=True)["days"][0]["runs"]
    assert [run["config_group"] for run in weekly] == groups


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


def test_routine_plans_crud_next_trigger_and_once_per_day_tick(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    targets = [{"id": "agent_memory__baseline_top50", "enabled": True}]
    saved = routine_plans.save_routine_plan(
        reports,
        "daily",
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
    nxt = routine_plans.compute_next_trigger(saved, routine_plans.plan_spec("daily"), now_dt=before)
    assert nxt == "2026-04-09T02:30:00+08:00"

    fired: list[dict] = []

    def fake_trigger(plan_id: str, cfg: dict) -> dict:
        assert plan_id == "daily"
        fired.append(dict(cfg))
        return {"batch_id": "2026-04-09"}

    def tick(at: datetime) -> dict:
        return routine_plans.check_and_run_due_plans(reports, trigger_fn=fake_trigger, now_dt=at)

    assert not tick(before)
    assert not tick(before.replace(hour=10, minute=19))  # outside the 15-minute grace period
    within_grace = before.replace(hour=2, minute=35)
    assert tick(within_grace) == {"daily": {"batch_id": "2026-04-09"}}
    assert not tick(within_grace)
    assert len(fired) == 1
    routine_plans.sync_routine_targets(
        reports,
        added_target_id="agent_memory__extra",
        removed_target_id="agent_memory__baseline_top50",
    )
    reloaded = routine_plans.load_plans(reports)
    assert reloaded["daily"]["targets"] == ["agent_memory__extra"]
    assert reloaded["daily"]["last_triggered_date"] == "2026-04-09"
    assert not reloaded["weekly_locomo"]["enabled"]


@pytest.mark.parametrize(
    ("plan_id", "day", "next_day"), [("daily", 11, 14), ("weekly_locomo", 12, 19)]
)
def test_plan_view_shows_pending_trigger_during_grace_until_fired(
    tmp_path: Path, plan_id: str, day: int, next_day: int
) -> None:
    scheduled = datetime(2026, 12, day, tzinfo=ZoneInfo("Asia/Shanghai"))
    saved = routine_plans.save_routine_plan(
        tmp_path, plan_id, {"enabled": True, "trigger_at": "00:00", "targets": ["baseline"]}
    )
    next_iso = scheduled.replace(day=next_day).isoformat(timespec="seconds")
    for minute in (0, 3, 15):
        view = routine_plans.plan_view(plan_id, saved, now_dt=scheduled.replace(minute=minute))
        assert view["next_trigger_at"] == scheduled.isoformat(timespec="seconds")
    after_grace = routine_plans.plan_view(plan_id, saved, now_dt=scheduled.replace(minute=16))
    assert after_grace["next_trigger_at"] == next_iso

    now = scheduled.replace(minute=3)
    fired = routine_plans.check_and_run_due_plans(
        tmp_path, trigger_fn=lambda *_: {"batch_id": "launched"}, now_dt=now
    )
    assert fired == {plan_id: {"batch_id": "launched"}}
    updated = routine_plans.load_plans(tmp_path)[plan_id]
    assert routine_plans.plan_view(plan_id, updated, now_dt=now)["next_trigger_at"] == next_iso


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


def test_migrate_shared_schedule_and_preserve_independent_histories(tmp_path: Path) -> None:
    friday = datetime(2026, 12, 11, tzinfo=ZoneInfo("Asia/Shanghai"))
    saturday = friday.replace(day=12)
    legacy = tmp_path / routine_plans.LEGACY_SCHEDULE_FILENAME
    original = json.dumps(
        {
            "enabled": True,
            "targets": ["baseline"],
            "trigger_at": "00:00",
            "deadline_at": "08:00",
            "last_trigger_date": "2026-12-10",
            "weekly_history": {"last_triggered_date": "2026-12-05", "last_batch_id": "previous"},
        }
    )
    legacy.write_text(original)
    plans = routine_plans.load_plans(tmp_path)
    assert plans["weekly_locomo"]["last_batch_id"] == "previous"
    assert plans["daily"]["last_triggered_date"] == "2026-12-10"
    assert legacy.read_text() == original
    calls = []

    def launch(plan_id, payload):
        calls.append((plan_id, payload))
        return {"batch_id": str(len(calls))}

    def tick(at):
        return routine_plans.check_and_run_due_plans(tmp_path, trigger_fn=launch, now_dt=at)

    assert not tick(friday.replace(day=10))
    assert tick(friday) == {"daily": {"batch_id": "1"}}
    assert not tick(friday.replace(hour=23, minute=59))
    spec = routine_plans.plan_spec("weekly_locomo")
    assert routine_plans.compute_next_trigger(
        plans["weekly_locomo"], spec, now_dt=friday
    ) == saturday.isoformat(timespec="seconds")
    assert tick(saturday) == {"weekly_locomo": {"batch_id": "2"}}
    assert not tick(saturday)
    assert not tick(saturday.replace(day=13))
    assert calls[0][1]["deadline_at"] == "08:00"
    weekly = calls[1][1]
    assert weekly["sampling_preset"] == "locomo_refined_full"
    assert weekly["targets"] == ["baseline"]
    assert weekly["is_official_main"] is False
    assert weekly["deadline_at"] == ""
    routine_plans.save_routine_plan(
        tmp_path, "weekly_locomo", {"enabled": True, "targets": ["other"]}
    )
    saved = routine_plans.load_plans(tmp_path)
    assert saved["daily"]["last_batch_id"] == "1"
    assert saved["daily"]["targets"] == ["baseline"]
    assert saved["weekly_locomo"]["last_batch_id"] == "2"
    assert saved["weekly_locomo"]["targets"] == ["other"]
    assert (
        routine_plans.compute_next_trigger(
            saved["daily"], routine_plans.plan_spec("daily"), now_dt=friday
        )
        == "2026-12-14T00:00:00+08:00"
    )
    assert (
        routine_plans.compute_next_trigger(saved["weekly_locomo"], spec, now_dt=saturday)
        == "2026-12-19T00:00:00+08:00"
    )


def test_invalid_plan_file_never_reactivates_legacy_schedule(tmp_path: Path) -> None:
    (tmp_path / routine_plans.LEGACY_SCHEDULE_FILENAME).write_text(
        '{"enabled":true,"targets":["baseline"]}'
    )
    plans = tmp_path / routine_plans.PLANS_FILENAME
    plans.write_text("{")
    with pytest.raises(ValueError):
        routine_plans.load_plans(tmp_path)
    assert plans.read_text() == "{"


def test_removed_last_target_cannot_start_all_targets(tmp_path: Path) -> None:
    routine_plans.save_routine_plan(tmp_path, "daily", {"enabled": True, "targets": ["only"]})
    routine_plans.sync_routine_targets(tmp_path, removed_target_id="only")
    assert routine_plans.load_plans(tmp_path)["daily"]["enabled"] is False


def test_busy_saturday_records_only_one_attempt(tmp_path: Path) -> None:
    saturday = datetime(2026, 12, 12, 1, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    routine_plans.save_routine_plan(
        tmp_path, "weekly_locomo", {"enabled": True, "trigger_at": "01:30", "targets": ["baseline"]}
    )

    def busy(plan_id, payload):
        assert plan_id == "weekly_locomo"
        assert payload["targets"] == ["baseline"]
        raise ConflictError("busy")

    fired = routine_plans.check_and_run_due_plans(tmp_path, trigger_fn=busy, now_dt=saturday)
    assert fired["weekly_locomo"]["status"] == "skipped_busy"
    assert not routine_plans.check_and_run_due_plans(tmp_path, trigger_fn=busy, now_dt=saturday)
    assert not routine_plans.load_plans(tmp_path)["daily"]["last_triggered_at"]


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("weekly_schedule", "weekly_routine"),
        ("daily_schedule", "daily_routine"),
        ("daily_manual", "custom_suite"),
        ("profile_suite", "comparison"),
    ],
)
def test_legacy_suite_kind_is_read_only(tmp_path: Path, source: str, kind: str) -> None:
    batch_id = "2026-12-12"
    path = tmp_path / batch_id / ".console-suite" / "suite.json"
    path.parent.mkdir(parents=True)
    raw = json.dumps({"trigger_source": source})
    path.write_text(raw)
    detail = daily_index.get_daily_run_detail(tmp_path, batch_id)
    assert detail["kind"] == kind
    assert path.read_text() == raw


def test_daily_skips_weekly_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    day = tmp_path / "2026-12-12"
    _write_report(day / "baseline")
    (day / ".console-suite").mkdir()
    (day / ".console-suite" / "suite.json").write_text('{"routine_plan":"weekly_locomo"}')

    def unexpected_read(path: Path) -> None:
        pytest.fail(f"daily navigation should skip weekly reports before parsing {path}")

    monkeypatch.setattr(daily_index, "read_daily_report_summary", unexpected_read)
    assert daily_index.daily_reports_catalog(tmp_path, official_only=True)["days"] == []


def test_large_report_projection_matches_small_report(tmp_path: Path) -> None:
    from unittest.mock import patch

    from mem_eval_workbench.server.services import report_projection

    _write_report(tmp_path)
    path = tmp_path / "daily_eval_report.json"
    doc = json.loads(path.read_bytes())
    doc["3_question_results_and_accuracy"]["failure_diagnosis_summary"] = {"by_category": []}
    doc["5_question_duration_by_stage"]["summary"] = {"run_wall_seconds": 15}
    path.write_text(json.dumps(doc), encoding="utf-8")
    expected = daily_index.read_daily_report_summary(path)
    for key, section in doc.items():
        if key.startswith(("3_", "4_", "5_")):
            section["questions"] = [{"content": "题目" * 30000}]
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    with patch.object(report_projection, "safe_read_json") as full_read:
        assert daily_index.read_daily_report_summary(path) == expected
        full_read.assert_not_called()


def test_summaries_share_one_parse_and_drop_all_question_arrays(tmp_path: Path) -> None:
    from unittest.mock import patch

    from mem_eval_workbench.server.services import report_projection

    folder = tmp_path / "run"
    folder.mkdir()
    path = folder / "daily_eval_report.json"
    _write_report(folder)
    doc = json.loads(path.read_text(encoding="utf-8"))
    for key in list(doc):
        if key.startswith(("3_", "4_", "5_")):
            doc[key]["questions"] = [{"query_id": "not-for-the-list"}]
    path.write_text(json.dumps(doc), encoding="utf-8")
    with patch.object(
        report_projection, "safe_read_json", wraps=report_projection.safe_read_json
    ) as read:
        compact = daily_index.read_daily_report_summary(path)
        assert "not-for-the-list" not in json.dumps(compact)
        assert report_projection.task_report_summary(tmp_path) == (82.5, 422, 422)
        read.assert_called_once()
