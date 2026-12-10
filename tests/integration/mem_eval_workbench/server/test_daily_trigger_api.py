"""Integration tests for daily trigger API, /api/launch single & suite, and Explorer API."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from mem_eval_workbench.server import WorkbenchConfig, create_app

SAME_ORIGIN = {"Origin": "http://testserver"}


def _setup_client(tmp_path: Path) -> tuple[TestClient, Path, Path]:
    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    reports = bench / "reports"
    reports.mkdir(parents=True)
    sut.mkdir(parents=True)
    cfg = WorkbenchConfig(bench=bench, sut=sut, root=root, daily_reports=reports)
    return TestClient(create_app(cfg)), root, reports


def test_daily_trigger_start_conflict_stop_schedule_and_delete(tmp_path: Path) -> None:
    client, _, reports = _setup_client(tmp_path)

    # Trigger defaults & schedule
    td = client.get("/api/daily/trigger-defaults")
    assert td.status_code == 200
    assert td.json()["default_ref"] == "mem2.0"

    sched = client.post(
        "/api/daily/schedule",
        json={
            "enabled": True,
            "trigger_at": "01:30",
            "deadline_at": "08:00",
            "targets": [td.json()["available_targets"][0]["id"]],
            "sampling_preset": "daily_422",
            "sut_mode": "branch",
        },
        headers=SAME_ORIGIN,
    )
    assert sched.status_code == 200
    assert sched.json()["enabled"] is True

    # Start daily run (mocked Popen with live PID)
    with patch("mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen") as mp:
        mp.return_value = SimpleNamespace(pid=os.getpid())
        started = client.post(
            "/api/daily/runs",
            json={"sampling_preset": "smoke_8", "targets": ["agent_memory__baseline_top50"]},
            headers=SAME_ORIGIN,
        )
        assert started.status_code == 202
        batch_id = started.json()["batch_id"]

        # Active status reports running
        active = client.get("/api/daily/runs/active")
        assert active.status_code == 200
        assert active.json()["active"] is True
        assert active.json()["batch_id"] == batch_id

        # Second trigger returns 409
        again = client.post("/api/daily/runs", json={}, headers=SAME_ORIGIN)
        assert again.status_code == 409

        # Detail & list
        assert client.get(f"/api/daily/runs/{batch_id}").status_code == 200
        assert len(client.get("/api/daily/runs").json()["runs"]) >= 1

        # Stop active run
        with patch("mem_eval_workbench.server.services.daily_trigger_service.os.killpg"):
            stopped = client.post("/api/daily/runs/stop", json={}, headers=SAME_ORIGIN)
            assert stopped.status_code == 200
            assert stopped.json()["stopping"] is True

    # Delete finished batch
    deleted = client.post(
        f"/api/daily/runs/{batch_id}/delete",
        json={"confirm_batch_id": batch_id},
        headers=SAME_ORIGIN,
    )
    assert deleted.status_code == 200
    assert not (reports / batch_id).exists()


def test_launch_single_and_suite_via_api(tmp_path: Path) -> None:
    client, _, _ = _setup_client(tmp_path)
    profiles = client.get("/api/system-profiles").json()["profiles"]
    assert len(profiles) >= 2
    p1_id, p2_id = profiles[0]["id"], profiles[1]["id"]

    with patch("mem_eval_workbench.server.services.task_service.subprocess.Popen") as task_popen:
        task_popen.return_value = SimpleNamespace(pid=999999)
        single = client.post(
            "/api/launch",
            json={"profile_ids": [p1_id], "sample": "one"},
            headers=SAME_ORIGIN,
        )
        assert single.status_code == 201
        assert single.json()["mode"] == "single"

    with patch(
        "mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen"
    ) as suite_popen:
        suite_popen.return_value = SimpleNamespace(pid=999999)
        suite = client.post(
            "/api/launch",
            json={"profile_ids": [p1_id, p2_id], "sample": "mini"},
            headers=SAME_ORIGIN,
        )
        assert suite.status_code == 202
        assert suite.json()["mode"] == "suite"


def test_explorer_api_routes(tmp_path: Path) -> None:
    client, root, _ = _setup_client(tmp_path)
    tid = "d" * 32
    shash = "e" * 64
    folder = root / tid
    bdir = folder / "run" / "artifacts" / "canonical" / "history-builds"
    bdir.mkdir(parents=True)
    scope = {"org": "local", "space": "default", "user": "dev", "agent": "", "session": ""}
    (folder / "task.json").write_text(
        json.dumps(
            {
                "id": tid,
                "created": "2026-04-12T00:00:00+00:00",
                "status": "succeeded",
                "config": {"name": "Expl", "subject_id": "agent_memory", "cutoff": 10},
            }
        ),
        encoding="utf-8",
    )
    (folder / "execution.log").write_text("explorer log\n", encoding="utf-8")
    (folder / "run" / "mini8-run.json").write_text(json.dumps({"run_id": "r1"}), encoding="utf-8")
    (bdir / f"{shash}.json").write_text(
        json.dumps(
            {
                "history_id": "h1",
                "source_id": "locomo",
                "memory_store_allocation": {
                    "schema_version": 1,
                    "memory_store_id": "2" * 64,
                    "run_id": "r1",
                    "sample_id": 0,
                    "sample_attempt": 1,
                    "purpose": "formal_eval",
                    "method_fingerprint": "f" * 64,
                    "created_at": "2026-04-12T00:00:00+00:00",
                    "scope": scope,
                    "redis": {
                        "url_identity": "redis://127.0.0.1:6399/0",
                        "database": 0,
                        "scope_prefix": "local:default:dev:_:_:",
                    },
                    "elasticsearch": {
                        "endpoint_identity": "http://127.0.0.1:9299",
                        "indexes": ["i0", "i1", "i2"],
                    },
                    "milvus": {
                        "uri_identity": "http://127.0.0.1:19599",
                        "collections": ["c0", "c1", "c2"],
                    },
                },
                "persisted_units": [{"id": "u1", "scope": scope, "tier": "core", "content": "hi"}],
            }
        ),
        encoding="utf-8",
    )

    assert len(client.get("/api/explorer").json()["tasks"]) == 1
    assert len(client.get(f"/api/explorer/{tid}/stores").json()["stores"]) == 1
    assert client.get(f"/api/explorer/{tid}/questions").status_code == 200
    assert client.get(f"/api/explorer/{tid}/{shash}/logs").json()["text"] == "explorer log\n"
    listed = client.post(
        f"/api/explorer/{tid}/{shash}/list",
        json={"scope": scope},
        headers=SAME_ORIGIN,
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
