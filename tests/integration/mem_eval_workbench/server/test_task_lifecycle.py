"""Integration tests for full task lifecycle, worker execution, reports, and diffs."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.server.services import task_executor, task_store

SAME_ORIGIN = {"Origin": "http://testserver"}


def _seed_task_report(folder: Path, score: float = 85.0) -> None:
    run_dir = folder / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 2,
        "1_test_subject": {
            "subject_id": "agent_memory",
            "subject_name": "Agent Memory",
            "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
            "ref": "mem2.0",
            "commit": "1234567890abcdef",
            "selection": {"selection_key": "mini-8"},
        },
        "2_config_group": {
            "config_group": "baseline_top10",
            "primary_cutoff": 10,
            "cutoffs": [10],
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": 10,
            "overall_accuracy": {
                "overall_mean_score_percent": score,
                "planned_questions": 1,
                "succeeded_questions": 1,
            },
            "by_dataset": {"locomo": {"mean_score_percent": score, "total": 1}},
            "by_family": {"factual": {"mean_score_percent": score, "total": 1}},
            "questions": [
                {
                    "query_id": "q-1",
                    "source_id": "locomo",
                    "canonical_family": "factual",
                    "history_id": "h-1",
                    "question": "What color?",
                    "ground_truth": "blue",
                    "prediction": "blue",
                    "score": score / 100.0,
                    "passed": score >= 50.0,
                }
            ],
        },
        "4_question_token_usage_by_stage": {"totals_by_stage": {}},
        "5_question_duration_by_stage": {"latency_profile": {}},
        "6_cache_hit_rate_stats": {},
    }
    (run_dir / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")
    (run_dir / "daily_eval_report.html").write_text(
        "<html><head><title>R</title></head><body>report</body></html>", encoding="utf-8"
    )
    (run_dir / "daily_eval_report.md").write_text("# Report\n", encoding="utf-8")


def test_task_crud_start_conflict_stop_reports_and_delete(tmp_path: Path) -> None:
    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    bench.mkdir()
    sut.mkdir()
    cfg = WorkbenchConfig(bench=bench, sut=sut, root=root, max_concurrent=1)
    client = TestClient(create_app(cfg))

    created = client.post(
        "/api/tasks", json={"name": "Task One", "sample": "one"}, headers=SAME_ORIGIN
    )
    assert created.status_code == 201
    t1 = created.json()["id"]

    saved = client.post(
        f"/api/tasks/{t1}/save",
        json={"name": "Task One Edited", "sample": "one", "cutoff": 15},
        headers=SAME_ORIGIN,
    )
    assert saved.status_code == 200
    assert saved.json()["config"]["cutoff"] == 15

    # Mock Popen to return current PID so it appears alive for concurrency test
    with patch("mem_eval_workbench.server.services.task_service.subprocess.Popen") as mock_popen:
        mock_popen.return_value = SimpleNamespace(pid=os.getpid())
        started = client.post(f"/api/tasks/{t1}/start", json={}, headers=SAME_ORIGIN)
        assert started.status_code == 202
        assert started.json()["status"] == "running"

        # Second task hits max_concurrent=1 -> 409 Conflict
        t2 = client.post(
            "/api/tasks", json={"name": "Task Two", "sample": "one"}, headers=SAME_ORIGIN
        ).json()["id"]
        blocked = client.post(f"/api/tasks/{t2}/start", json={}, headers=SAME_ORIGIN)
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "conflict"

    # Cannot delete while running
    assert client.delete(f"/api/tasks/{t1}", headers=SAME_ORIGIN).status_code == 409

    # Stop task (mock os.killpg/kill so we don't signal pytest!)
    with patch("mem_eval_workbench.server.services.task_service.os.killpg"):
        stopped = client.post(f"/api/tasks/{t1}/stop", json={}, headers=SAME_ORIGIN)
        assert stopped.status_code == 200
        assert stopped.json()["status"] == "stopping"

    # Write report files & test report/artifact/diff/comparison routes
    _seed_task_report(root / t1, score=80.0)
    _seed_task_report(root / t2, score=90.0)
    (root / t1 / "execution.log").write_text("worker started\n", encoding="utf-8")

    assert client.get(f"/api/tasks/{t1}/logs").json()["text"] == "worker started\n"
    assert client.get(f"/api/tasks/{t1}/artifacts").json()["count"] >= 3
    assert client.get(f"/api/tasks/{t1}/reports").json()["has_report"] is True

    html_rep = client.get(f"/reports/{t1}/daily_eval_report.html")
    assert html_rep.status_code == 200
    assert 'meta name="mem2-console"' in html_rep.text
    assert "sandbox" in html_rep.headers["Content-Security-Policy"]

    assert client.get(f"/reports/{t1}/daily_eval_report.json").status_code == 200
    assert client.get(f"/comparisons/{t1}/{t2}").status_code == 200
    assert client.get(f"/diffs/{t1}/{t2}/daily_diff.json").status_code == 200
    assert client.get(f"/api/tasks/compare?ids={t1},{t2}").status_code == 200

    # Mark finished and delete
    doc = task_store.read_task(root / t1)
    doc["status"] = "succeeded"
    task_store.write_json(root / t1 / "task.json", doc)
    assert client.delete(f"/api/tasks/{t1}", headers=SAME_ORIGIN).status_code == 200


def test_task_executor_runs_with_mocked_daily_runner(tmp_path: Path) -> None:
    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    bench.mkdir()
    sut.mkdir()
    folder = root / ("c" * 32)
    folder.mkdir(parents=True)
    task_store.write_json(
        folder / "task.json",
        {
            "id": "c" * 32,
            "created": "2026-04-12T00:00:00+00:00",
            "status": "queued",
            "config": {
                "subject_id": "agent_memory",
                "name": "Exec Test",
                "sample": "one",
                "endpoint": "https://llm.example.invalid/v1",
                "model": "DeepSeek-V4.1-Flash-1017",
                "max_tokens": 1024,
                "cutoff": 10,
                "workers": 1,
                "backend_mode": "ephemeral-docker",
                "environment": {"backend_image": "agent-memory-daily-backends:v2"},
            },
        },
    )

    events: list[str] = []

    @contextmanager
    def fake_backend(cfg: dict, task_folder: Path):
        del cfg, task_folder
        events.append("backend_enter")
        try:
            yield
        finally:
            events.append("backend_exit")

    def fake_run(suite_path: Path, task_folder: Path, b: Path, s: Path) -> int:
        del b, s
        assert suite_path.is_file()
        events.append("run_target")
        _seed_task_report(task_folder, score=91.0)
        return 0

    with (
        patch.object(task_executor, "_open_backend_context", side_effect=fake_backend),
        patch.object(task_executor, "_run_target_via_daily", side_effect=fake_run),
    ):
        rc = task_executor.execute_task(folder, bench=bench, sut=sut)

    assert rc == 0
    assert events == ["backend_enter", "run_target", "backend_exit"]
    final_doc = task_store.read_task(folder)
    assert final_doc["status"] == "succeeded"
    assert final_doc["has_report"] is True
    assert final_doc["ephemeral_backend_destroyed"] is True
