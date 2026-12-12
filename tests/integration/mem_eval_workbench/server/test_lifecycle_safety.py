"""Process and filesystem faults must not corrupt a different or still-live evaluation."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from mem_eval.common.atomic_io import file_lock
from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import (
    daily_live,
    daily_trigger_service,
    task_service,
    task_store,
)

ORIGIN = {"Origin": "http://testserver"}
BATCH = "2026-12-12"
PID = 7654321


def _client(root: Path) -> TestClient:
    reports = root / "reports"
    reports.mkdir(exist_ok=True)
    config = WorkbenchConfig(bench=root, sut=root, root=root / "tasks", daily_reports=reports)
    return TestClient(create_app(config))


def _batch(root: Path, status: str) -> Path:
    reports = root / "reports"
    (reports / BATCH).mkdir(parents=True)
    state = reports / daily_live.STATE_FILENAME
    task_store.write_json(state, {"batch_id": BATCH, "pid": PID, "status": status})
    return state


def _task(root: Path, tid: str, **fields: object) -> Path:
    folder = root / "tasks" / tid
    folder.mkdir(parents=True)
    task_store.write_json(folder / "task.json", {"id": tid, **fields})
    return folder


def test_stale_mirror_stop_never_signals_a_different_batch(tmp_path: Path) -> None:
    state = _batch(tmp_path, "running")
    original = state.read_bytes()
    mirror = _task(tmp_path, "a" * 32, status="succeeded", daily_batch_id="2026-12-11")
    client = _client(tmp_path)
    with (
        file_lock(state.parent / ".daily-suite.lock"),
        patch.object(task_store, "pid_alive", return_value=True),
        patch("os.killpg") as killpg,
        patch("os.kill") as kill,
    ):
        result = client.post(f"/api/tasks/{mirror.name}/stop", headers=ORIGIN)
    killpg.assert_not_called()
    kill.assert_not_called()
    assert state.read_bytes() == original
    assert result.status_code == 409


@pytest.mark.parametrize(("pid_alive", "locked"), [(True, True), (True, False), (False, True)])
def test_stopping_batch_keeps_its_slot_until_runner_exits_and_unlocks(
    tmp_path: Path, pid_alive: bool, locked: bool
) -> None:
    state = _batch(tmp_path, "stopping")
    client = _client(tmp_path)
    lock = file_lock(state.parent / ".daily-suite.lock") if locked else nullcontext()
    with (
        lock,
        patch.object(task_store, "pid_alive", return_value=pid_alive),
        patch("subprocess.Popen") as spawn,
        patch("shutil.rmtree") as delete,
    ):
        spawn.return_value = SimpleNamespace(pid=PID + 1)
        active = client.get("/api/daily/runs/active").json()
        removal = client.post(
            f"/api/daily/runs/{BATCH}/delete", json={"confirm_batch_id": BATCH}, headers=ORIGIN
        )
        launch = client.post("/api/daily/runs", json={}, headers=ORIGIN)
    delete.assert_not_called()
    spawn.assert_not_called()
    assert removal.status_code == launch.status_code == 409
    assert active["active"] and not active["can_stop"]


def test_spawn_error_does_not_permanently_reserve_the_daily_slot(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    context = daily_trigger_service.DailyRunLaunchContext(
        bench=tmp_path, sut=tmp_path, kit=tmp_path, batch_id=BATCH
    )
    with (
        patch("subprocess.Popen", side_effect=OSError("could not spawn")),
        patch("shutil.rmtree"),
        pytest.raises(OSError),
    ):
        daily_trigger_service.start_daily_run(reports, {}, context)
    assert not daily_live.get_daily_run_status(reports)["active"]
    retry = daily_trigger_service.DailyRunLaunchContext(
        bench=tmp_path, sut=tmp_path, kit=tmp_path, batch_id="2026-12-13"
    )
    with patch("subprocess.Popen", return_value=SimpleNamespace(pid=PID)):
        assert daily_trigger_service.start_daily_run(reports, {}, retry)["started"]


def test_profile_state_write_failure_after_spawn_preserves_batch(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    context = daily_trigger_service.DailyRunLaunchContext(
        bench=tmp_path, sut=tmp_path, kit=tmp_path, batch_id=BATCH
    )
    replace = os.replace
    with (
        patch("subprocess.Popen", return_value=SimpleNamespace(pid=PID)) as spawn,
        patch.object(
            daily_trigger_service,
            "synthesize_profile_suite",
            return_value=(tmp_path / "suite.yml", ["test"], {}, "custom"),
        ),
        patch("shutil.rmtree") as delete,
    ):

        def fail_after_spawn(source: str, target: Path) -> None:
            if spawn.called and Path(target).name == daily_live.STATE_FILENAME:
                raise OSError("failed to persist PID")
            replace(source, target)

        with patch("os.replace", side_effect=fail_after_spawn), pytest.raises(OSError):
            daily_trigger_service.launch_profile_suite(reports, [], context)
    spawn.assert_called_once()
    delete.assert_not_called()
    assert (reports / BATCH / ".console-suite" / "suite.json").exists()


def test_concurrent_starts_respect_single_slot_while_first_pid_is_pending(tmp_path: Path) -> None:
    config = {"sample": "mini", "subject_id": "agent_memory", "backend_mode": "ephemeral-docker"}
    drafts = [_task(tmp_path, key * 32, status="draft", config=config) for key in "ab"]
    options = task_service.TaskStartOptions(
        bench=tmp_path, sut=tmp_path, revision="test", config=config, max_concurrent=1
    )
    pending, release = threading.Event(), threading.Event()

    def spawn(*args: object, **kwargs: object) -> SimpleNamespace:
        pending.set()
        assert release.wait(timeout=5)
        return SimpleNamespace(pid=PID)

    with (
        patch("subprocess.Popen", side_effect=spawn) as popen,
        patch.object(task_store, "pid_alive", side_effect=lambda pid: pid == PID),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first = pool.submit(task_service.start_task, drafts[0], options)
        assert pending.wait(timeout=5)
        second = pool.submit(task_service.start_task, drafts[1], options)
        # A serialized launcher can block here. A reservation-based one can reject immediately.
        second.add_done_callback(lambda _: release.set())
        release.wait(timeout=0.5)
        release.set()
        assert first.result()["status"] == "running"
        with pytest.raises(ConflictError):
            second.result()
    popen.assert_called_once()


@pytest.mark.parametrize("report", ["{", "{}", ""])
def test_corrupt_report_is_not_success_evidence(tmp_path: Path, report: str) -> None:
    folder = _task(tmp_path, "b" * 32, status="running", pid=PID)
    (folder / "run").mkdir()
    (folder / "run" / "daily_eval_report.json").write_text(report, encoding="utf-8")
    with patch.object(task_store, "pid_alive", return_value=False):
        task = task_service.inspect_task(folder)
    assert task["status"] != "succeeded"


def test_list_and_detail_get_do_not_persist_inferred_terminal_state(tmp_path: Path) -> None:
    client = _client(tmp_path)
    folder = _task(tmp_path, "c" * 32, status="running", pid=PID)
    original = (folder / "task.json").read_bytes()
    with patch.object(task_store, "pid_alive", return_value=False):
        for path in ("/api/tasks", f"/api/tasks/{folder.name}"):
            assert client.get(path).status_code == 200
            assert (folder / "task.json").read_bytes() == original


def test_status_and_mirror_cleanup_do_not_follow_external_paths(tmp_path: Path) -> None:
    state = _batch(tmp_path, "starting")
    unrelated = _task(tmp_path, "a" * 32, status="draft")
    other = tmp_path / "metadata.json"
    task_store.write_json(other, {"daily_batch_id": BATCH})
    (unrelated / "task.json").unlink()
    (unrelated / "task.json").symlink_to(other)
    task_store.write_json(
        state, {"batch_id": "../tasks", "status": "starting", "log_path": str(other)}
    )
    status = daily_live.get_daily_run_status(state.parent)
    assert status["targets"] == []
    assert not status["log_tail"]
    state.unlink()
    (state.parent / BATCH / "baseline").mkdir()
    response = daily_trigger_service.delete_daily_batch(
        state.parent, BATCH, task_root=unrelated.parent, confirm_batch_id=BATCH
    )
    assert response["deleted_mirror_tasks"] == []
    assert unrelated.is_dir()
