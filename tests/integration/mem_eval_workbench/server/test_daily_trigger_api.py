"""Integration tests for daily trigger API, /api/launch single & suite, and Explorer API."""

from __future__ import annotations

import json
import os
import stat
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
        "/api/routine-plans/daily",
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
            stop = {"batch_id": batch_id, "instance_id": active.json()["instance_id"]}
            assert (
                client.post("/api/daily/runs/stop", json={}, headers=SAME_ORIGIN).status_code == 422
            )
            stale = {**stop, "instance_id": "stale"}
            assert (
                client.post("/api/daily/runs/stop", json=stale, headers=SAME_ORIGIN).status_code
                == 409
            )
            stopped = client.post("/api/daily/runs/stop", json=stop, headers=SAME_ORIGIN)
            assert stopped.status_code == 200
            assert stopped.json()["stopping"] is True

            again = client.post("/api/daily/runs/stop", json=stop, headers=SAME_ORIGIN)
            assert again.status_code == 200
    # Simulate the runner exiting after shutdown, before deleting the batch.
    state = reports / ".daily-trigger-state.json"
    state.write_text("{}", encoding="utf-8")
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


def test_resolve_ref_api_branch_and_mr_without_errors(tmp_path: Path) -> None:
    client, _, _ = _setup_client(tmp_path)
    fake_sha = "a" * 40
    with patch("mem_eval_workbench.daily.sut_source.ls_remote_commit", return_value=fake_sha):
        resp_branch = client.post(
            "/api/daily/resolve-ref",
            json={
                "mode": "branch",
                "repo_url": "https://gitcode.com/openJiuwen/agent-memory.git",
                "ref": "mem2.0",
            },
            headers=SAME_ORIGIN,
        )
        assert resp_branch.status_code == 200
        body = resp_branch.json()
        assert body["commit"] == fake_sha
        assert body["ref"] == "mem2.0"
        assert body["is_official_main"] is True

        resp_mr = client.post(
            "/api/daily/resolve-ref",
            json={"mode": "mr", "mr": "42"},
            headers=SAME_ORIGIN,
        )
        assert resp_mr.status_code == 200
        mr_body = resp_mr.json()
        assert mr_body["commit"] == fake_sha
        assert mr_body["sut_mr"] == "42"
        assert mr_body["ref"] == "PR#42"
        assert mr_body["is_official_main"] is False


def test_delete_official_daily_batch_requires_confirm_batch_id(tmp_path: Path) -> None:
    client, _, reports = _setup_client(tmp_path)
    batch_id = "2026-04-10"
    run_dir = reports / batch_id / "agent_memory__baseline_top50"
    run_dir.mkdir(parents=True)
    (run_dir / "daily_eval_report.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "1_test_subject": {
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                    "ref": "mem2.0",
                    "commit": "abcdef1234567890",
                    "selection": {"selection_key": "daily-422-v1"},
                },
                "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
                "3_question_results_and_accuracy": {
                    "primary_cutoff": 50,
                    "overall_accuracy": {
                        "overall_mean_score_percent": 82.0,
                        "planned_questions": 422,
                        "succeeded_questions": 422,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    resp_delete_no_confirm = client.delete(
        f"/api/daily/runs/{batch_id}",
        headers=SAME_ORIGIN,
    )
    assert resp_delete_no_confirm.status_code == 400
    assert (reports / batch_id).is_dir()

    resp_post_empty = client.post(
        f"/api/daily/runs/{batch_id}/delete",
        json={},
        headers=SAME_ORIGIN,
    )
    assert resp_post_empty.status_code == 400
    assert (reports / batch_id).is_dir()

    resp_ok = client.post(
        f"/api/daily/runs/{batch_id}/delete",
        json={"confirm_batch_id": batch_id},
        headers=SAME_ORIGIN,
    )
    assert resp_ok.status_code == 200
    assert not (reports / batch_id).exists()


def test_delete_daily_batch_cascades_linked_mirror_tasks(tmp_path: Path) -> None:
    client, root, reports = _setup_client(tmp_path)
    batch_id = "2026-12-10_14-48-18"
    (reports / batch_id / "agent_memory__baseline_top50").mkdir(parents=True)
    (reports / batch_id / ".console-suite").mkdir(parents=True)
    (reports / batch_id / ".console-suite" / "suite.json").write_text(
        json.dumps({"trigger_source": "profile_suite", "is_official_main": False}),
        encoding="utf-8",
    )

    mirror_id = "a" * 32
    other_batch_id = "b" * 32
    standalone_id = "c" * 32
    for tid, bid in (
        (mirror_id, batch_id),
        (other_batch_id, "2026-12-11_00-00-16"),
        (standalone_id, None),
    ):
        tdir = root / tid
        tdir.mkdir(parents=True, exist_ok=True)
        doc = {
            "id": tid,
            "created": "2026-12-10T14:50:00+08:00",
            "status": "succeeded",
            "daily_batch_id": bid,
            "config": {"name": f"Task-{tid[:4]}", "subject_id": "agent_memory", "cutoff": 50},
        }
        (tdir / "task.json").write_text(json.dumps(doc), encoding="utf-8")

    resp = client.post(
        f"/api/daily/runs/{batch_id}/delete",
        json={"confirm_batch_id": batch_id},
        headers=SAME_ORIGIN,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted"] is True
    assert body["deleted_mirror_tasks"] == [mirror_id]
    assert not (reports / batch_id).exists()
    assert not (root / mirror_id).exists()
    assert (root / other_batch_id).is_dir()
    assert (root / standalone_id).is_dir()


def test_daily_runs_forwards_flags_alerts_and_launch_suite_synthesizes_yaml(
    tmp_path: Path,
) -> None:
    from mem_eval_workbench.daily.suite_config import load_suite_config

    client, _, reports = _setup_client(tmp_path)
    alert_res = client.post(
        "/api/alerts/policy",
        json={
            "enabled": True,
            "webhook_url": "https://hooks.example.invalid/mem-eval",
            "max_score_drop_pct": 2.5,
            "max_retrieval_p95_increase_pct": 20.0,
            "notify_on_judge_change": True,
        },
        headers=SAME_ORIGIN,
    )
    assert alert_res.status_code == 200

    with patch("mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen") as mp:
        mp.return_value = SimpleNamespace(pid=999999)
        started = client.post(
            "/api/daily/runs",
            json={
                "sampling_preset": "smoke_8",
                "deadline_at": "07:30",
                "sut_repo": "https://gitcode.com/fork/agent-memory.git",
                "sut_ref": "feat/demo",
                "targets": ["agent_memory__baseline_top50"],
            },
            headers=SAME_ORIGIN,
        )
        assert started.status_code == 202
        cmd = mp.call_args.args[0]
        env = mp.call_args.kwargs["env"]
        assert "--deadline-at" in cmd and "07:30" in cmd
        assert "--sampling-preset" in cmd and "smoke_8" in cmd
        assert "--sut-repo" in cmd and "https://gitcode.com/fork/agent-memory.git" in cmd
        assert "--sut-ref" in cmd and "feat/demo" in cmd
        assert env["DAILY_NOTIFY_WEBHOOK_URL"] == "https://hooks.example.invalid/mem-eval"

    profiles = client.get("/api/system-profiles").json()["profiles"]
    p1_id, p2_id = profiles[0]["id"], profiles[1]["id"]
    with patch("mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen") as sp:
        sp.return_value = SimpleNamespace(pid=999999)
        launched = client.post(
            "/api/launch",
            json={
                "profile_ids": [p1_id, p2_id],
                "sample": "one",
                "deadline_at": "06:15",
                "sut_source": {"ref": "feat/compare"},
                "runtime": {"workers": 4, "backend_mode": "ephemeral-docker"},
                "service_keys": {"api_key": "sk-suite-1", "embedding_api_key": "sk-emb-1"},
            },
            headers=SAME_ORIGIN,
        )
        assert launched.status_code == 202
        batch_id = launched.json()["batch"]["batch_id"]
        suite_yml = reports / batch_id / ".console-suite" / "suite.yml"
        assert suite_yml.is_file()
        loaded_suite = load_suite_config(suite_yml)
        assert len(loaded_suite.targets) >= 2
        cmd = sp.call_args.args[0]
        env = sp.call_args.kwargs["env"]
        assert "--suite-config" in cmd and str(suite_yml.resolve()) in cmd
        assert "--targets" in cmd
        assert "--deadline-at" in cmd and "06:15" in cmd
        assert "--sut-ref" in cmd and "feat/compare" in cmd
        assert env["API_KEY"] == "sk-suite-1"
        assert env["MINI8_PROVIDER_KEY"] == "sk-suite-1"
        assert env["EMBED_API_KEY"] == "sk-emb-1"
        assert env["MINI8_DISABLE_KEY_POOL"] == "1"
        assert not any(k.startswith("MINI8_SVC_") for k in env)


def test_custom_comparison_can_use_full_locomo_without_becoming_a_weekly_run(
    tmp_path: Path,
) -> None:
    client, _, reports = _setup_client(tmp_path)
    samples = client.get("/api/defaults").json()["samples"]
    assert samples["locomo_refined_full"]["count"] == 1382
    profiles = client.get("/api/system-profiles").json()["profiles"]
    payload = {"profile_ids": [p["id"] for p in profiles[:2]], "sample": "locomo_refined_full"}
    with patch("mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen") as proc:
        proc.return_value = SimpleNamespace(pid=999999)
        launched = client.post("/api/launch", json=payload, headers=SAME_ORIGIN)
    assert launched.status_code == 202, launched.text
    folder = reports / launched.json()["batch"]["batch_id"] / ".console-suite"
    meta = json.loads((folder / "suite.json").read_text(encoding="utf-8"))
    assert meta["trigger_source"] == "profile_suite"
    assert not meta.get("routine_plan")
    assert meta["sampling_preset"] == "locomo_refined_full"
    assert "locomo-refined-full.yml" in (folder / "suite.yml").read_text(encoding="utf-8")


def test_launch_preserves_provider_key_pool_unless_explicit_api_key_override(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from mem_eval_workbench.server.services import task_executor

    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    reports = bench / "reports"
    reports.mkdir(parents=True)
    sut.mkdir(parents=True)
    keys_file = tmp_path / "pool_keys.txt"
    keys_file.write_text("sk-k1\nsk-k2\nsk-k3\n", encoding="utf-8")
    (bench / "local.env").write_text(
        f'export MINI8_PROVIDER_KEYS_FILE="{keys_file}"\nexport API_KEY="sk-default"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("MINI8_PROVIDER_KEYS_FILE", raising=False)
    monkeypatch.delenv("MINI8_PROVIDER_KEYS", raising=False)
    monkeypatch.delenv("MINI8_DISABLE_KEY_POOL", raising=False)

    cfg = WorkbenchConfig(
        bench=bench, sut=sut, root=root, daily_reports=reports, credential="sk-fallback"
    )
    client = TestClient(create_app(cfg))
    profiles = client.get("/api/system-profiles").json()["profiles"]
    p1_id, p2_id = profiles[0]["id"], profiles[1]["id"]

    # 1. Default single launch keeps key pool enabled and forwards local.env key pool file
    with patch("mem_eval_workbench.server.services.task_service.subprocess.Popen") as task_popen:
        task_popen.return_value = SimpleNamespace(pid=999999)
        res = client.post(
            "/api/launch",
            json={"profile_ids": [p1_id], "sample": "one"},
            headers=SAME_ORIGIN,
        )
        assert res.status_code == 201
        spawn_env = task_popen.call_args.kwargs["env"]
        assert "MINI8_DISABLE_KEY_POOL" not in spawn_env

        exec_env = task_executor._build_execution_env(  # pylint: disable=protected-access
            res.json()["task"]["config"],
            res.json()["task"],
            {"kit": cfg.resolved_kit_root(), "bench": bench, "sut": sut, "folder": root / "t1"},
            use_ephemeral=True,
        )
        assert exec_env["MINI8_PROVIDER_KEYS_FILE"] == str(keys_file)
        assert exec_env["PYTHONPATH"].split(os.pathsep)[0] == str(sut.resolve())

    # 2. Explicit temporary api_key disables key pool
    with patch("mem_eval_workbench.server.services.task_service.subprocess.Popen") as task_popen2:
        task_popen2.return_value = SimpleNamespace(pid=999999)
        res2 = client.post(
            "/api/launch",
            json={
                "profile_ids": [p1_id],
                "sample": "one",
                "service_keys": {"api_key": "sk-temp-single"},
            },
            headers=SAME_ORIGIN,
        )
        assert res2.status_code == 201
        spawn_env2 = task_popen2.call_args.kwargs["env"]
        assert spawn_env2["MINI8_DISABLE_KEY_POOL"] == "1"
        assert "MINI8_PROVIDER_KEYS_FILE" not in spawn_env2

    # 3. Default multi-profile suite preserves local.env MINI8_PROVIDER_KEYS_FILE
    with patch(
        "mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen"
    ) as suite_popen:
        suite_popen.return_value = SimpleNamespace(pid=999999)
        res3 = client.post(
            "/api/launch",
            json={"profile_ids": [p1_id, p2_id], "sample": "one"},
            headers=SAME_ORIGIN,
        )
        assert res3.status_code == 202
        suite_env = suite_popen.call_args.kwargs["env"]
        assert suite_env["MINI8_PROVIDER_KEYS_FILE"] == str(keys_file)
        assert "MINI8_DISABLE_KEY_POOL" not in suite_env


def test_weekly_daily_trigger_inherits_ephemeral_backend_clears_deadline_and_sets_readable_perms(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from mem_eval_workbench.server.config import default_kit_root
    from mem_eval_workbench.server.services import daily_trigger_service

    bench, sut = tmp_path / "bench", tmp_path / "sut"
    reports = bench / "reports"
    bench.mkdir(parents=True)
    sut.mkdir(parents=True)
    (bench / "local.env").write_text(
        "\n".join(
            [
                'export MINI8_BACKEND_MODE="${MINI8_BACKEND_MODE:-ephemeral-docker}"',
                'export MINI8_BACKEND_IMAGE="${MINI8_BACKEND_IMAGE:-mem-eval-backends:latest}"',
                'export DAILY_DEADLINE_AT="08:00"',
                'export MINI8_LLM_CACHE_MODE="read-write"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("MINI8_BACKEND_MODE", raising=False)
    monkeypatch.delenv("MINI8_BACKEND_IMAGE", raising=False)
    monkeypatch.delenv("DAILY_DEADLINE_AT", raising=False)
    monkeypatch.delenv("MINI8_LLM_CACHE_MODE", raising=False)

    prev_umask = os.umask(0o077)
    try:
        with patch(
            "mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen"
        ) as mp:
            mp.return_value = SimpleNamespace(pid=999999)
            started = daily_trigger_service.start_daily_run(
                reports,
                {
                    "targets": ["agent_memory__baseline_top50"],
                    "sampling_preset": "locomo_refined_full",
                    "deadline_at": "",
                    "is_official_main": False,
                },
                daily_trigger_service.DailyRunLaunchContext(
                    bench=bench,
                    kit=default_kit_root(),
                    sut=sut,
                    triggered_by="scheduler",
                    routine_plan="weekly_locomo",
                    trigger="schedule",
                    batch_id="2026-12-12",
                ),
            )
    finally:
        os.umask(prev_umask)

    assert started["batch_id"] == "2026-12-12"
    spawn_env = mp.call_args.kwargs["env"]
    assert spawn_env["MINI8_BACKEND_MODE"] == "ephemeral-docker"
    assert spawn_env["MINI8_BACKEND_IMAGE"] == "mem-eval-backends:latest"
    assert spawn_env["MINI8_LLM_CACHE_MODE"] == "read-write"
    assert spawn_env["DAILY_DEADLINE_AT"] == ""

    batch_dir = reports / "2026-12-12"
    suite_dir = batch_dir / ".console-suite"
    suite_json = suite_dir / "suite.json"
    assert stat.S_IMODE(reports.stat().st_mode) == 0o755
    assert stat.S_IMODE(batch_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(suite_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(suite_json.stat().st_mode) == 0o644


def test_weekly_plan_manual_rerun_keeps_schedule_and_origin(tmp_path: Path) -> None:
    client, _, reports = _setup_client(tmp_path)
    with patch(
        "mem_eval_workbench.server.services.routine_plans.detect_host_daily_cron",
        return_value=False,
    ):
        data = client.get("/api/routine-plans").json()
    assert [p["id"] for p in data["plans"]] == ["daily", "weekly_locomo"]
    targets = [t["id"] for t in data["available_targets"]][:2]
    assert len(targets) == 2
    url = "/api/routine-plans/weekly_locomo"

    def post(path, payload):
        return client.post(path, headers=SAME_ORIGIN, json=payload)

    assert post(url, {"sampling_preset": "daily_1152", "targets": targets}).status_code == 400
    assert post(url, {"enabled": True, "targets": targets}).status_code == 200
    saved = (reports / ".routine-plans.json").read_bytes()
    with patch(
        "mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen"
    ) as spawn:
        spawn.return_value = SimpleNamespace(pid=os.getpid())
        payload = {"routine_plan": "weekly_locomo", "targets": targets[1:]}
        for extra in (
            {"targets": []},
            {"targets": ["unknown"]},
            {"sampling_preset": "daily_1152"},
            {"suite_config": "elsewhere"},
        ):
            assert post("/api/daily/runs", payload | extra).status_code in (400, 422)
        spawn.assert_not_called()
        res = post("/api/daily/runs", payload | {"is_official_main": True})
        assert res.status_code == 202
        batch = res.json()["batch_id"]
        cmd = spawn.call_args.args[0]
        assert cmd[cmd.index("--targets") + 1] == targets[1]
        assert cmd[cmd.index("--sampling-preset") + 1] == "locomo_refined_full"
        assert "--deadline-at" not in cmd
        assert spawn.call_args.kwargs["env"]["DAILY_DEADLINE_AT"] == ""
        assert post(url + "/run", {}).status_code == 409
        detail = client.get(f"/api/daily/runs/{batch}").json()
        assert detail["kind"] == "weekly_routine"
        assert detail["is_formal_daily"] is False
        for doc in (
            res.json(),
            client.get("/api/daily/runs/active").json(),
            detail,
            json.loads((reports / batch / ".console-suite/suite.json").read_text()),
            json.loads((reports / ".daily-trigger-state.json").read_text()),
        ):
            assert doc["routine_plan"] == "weekly_locomo"
            assert doc["trigger"] == "manual"
            assert doc["is_official_main"] is False
    assert (reports / ".routine-plans.json").read_bytes() == saved


def test_run_saved_weekly_without_enabling_schedule(tmp_path: Path) -> None:
    client, _, _ = _setup_client(tmp_path)
    with patch(
        "mem_eval_workbench.server.services.daily_trigger_service.subprocess.Popen"
    ) as spawn:
        spawn.return_value = SimpleNamespace(pid=os.getpid())
        res = client.post("/api/routine-plans/weekly_locomo/run", headers=SAME_ORIGIN, json={})
        assert res.status_code == 202
        assert res.json()["trigger"] == "manual"
        assert res.json()["routine_plan"] == "weekly_locomo"
        assert res.json()["sampling_preset"] == "locomo_refined_full"
