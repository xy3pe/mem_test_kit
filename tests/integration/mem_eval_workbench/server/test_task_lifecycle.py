"""Integration tests for full task lifecycle, worker execution, reports, and diffs."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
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
    assert 'meta name="mem-eval-workbench"' in html_rep.text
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


@pytest.mark.parametrize("valid", [True, False])
def test_task_executor_runs_with_mocked_daily_runner(tmp_path: Path, valid: bool) -> None:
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
                "environment": {"backend_image": "mem-eval-backends:latest"},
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
        if not valid:
            (task_folder / "run" / "daily_eval_report.json").write_text("{}", encoding="utf-8")
        return 0

    with (
        patch.object(task_executor, "_open_backend_context", side_effect=fake_backend),
        patch.object(task_executor, "_run_target_via_daily", side_effect=fake_run),
    ):
        rc = task_executor.execute_task(folder, bench=bench, sut=sut)

    assert rc == (0 if valid else 1)
    assert events == ["backend_enter", "run_target", "backend_exit"]
    final_doc = task_store.read_task(folder)
    assert final_doc["status"] == ("succeeded" if valid else "failed")
    assert final_doc["has_report"] is valid
    assert final_doc["ephemeral_backend_destroyed"] is True


def test_start_task_maps_service_keys_without_dead_svc_vars(tmp_path: Path) -> None:
    from mem_eval_workbench.server.services import task_service

    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    bench.mkdir()
    sut.mkdir()
    created = task_service.create_task(
        root,
        {"name": "Key Map Task", "sample": "one"},
        task_service.TaskCreateOptions(bench=bench),
    )
    folder = root / created["id"]
    with patch("mem_eval_workbench.server.services.task_service.subprocess.Popen") as mp:
        mp.return_value = SimpleNamespace(pid=999999)
        task_service.start_task(
            folder,
            task_service.TaskStartOptions(
                bench=bench,
                sut=sut,
                revision="rev123",
                config=created["config"],
                key="sk-main",
                service_keys={
                    "qa_api_key": "sk-qa",
                    "judge_api_key": "sk-judge",
                    "embedding_api_key": "sk-emb",
                    "reranker": "sk-rerank",
                },
            ),
        )
        env = mp.call_args.kwargs["env"]
        assert env["API_KEY"] == "sk-main"
        assert env["MINI8_PROVIDER_KEY"] == "sk-main"
        assert env["QA_API_KEY"] == "sk-qa"
        assert env["JUDGE_API_KEY"] == "sk-judge"
        assert env["EMBED_API_KEY"] == "sk-emb"
        assert env["MINI8_RERANK_KEY"] == "sk-rerank"
        assert not any(k.startswith("MINI8_SVC_") for k in env)


def test_task_executor_exports_env_backend_overrides_sut_source_and_suite_fields(
    tmp_path: Path,
) -> None:
    from mem_eval_workbench.daily.suite_config import load_suite_config

    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    custom_co = tmp_path / "custom-sut"
    bench.mkdir()
    sut.mkdir()
    custom_co.mkdir()
    folder = root / ("a" * 32)
    folder.mkdir(parents=True)
    task_store.write_json(
        folder / "task.json",
        {
            "id": "a" * 32,
            "created": "2026-04-12T00:00:00+00:00",
            "status": "queued",
            "model_profile": {
                "id": "mp1",
                "roles": {
                    "memory_llm": {
                        "model": "MemModel",
                        "base_url": "https://mem.example.invalid/v1",
                        "max_tokens": 2048,
                    },
                    "qa_llm": {
                        "model": "QaModel",
                        "base_url": "https://qa.example.invalid/v1",
                        "max_tokens": 1024,
                    },
                    "judge_llm": {
                        "model": "JudgeModel",
                        "base_url": "https://judge.example.invalid/v1",
                        "max_tokens": 512,
                    },
                    "embedding": {
                        "model": "bge-m3:567m",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "dimensions": 1024,
                    },
                },
            },
            "config": {
                "subject_id": "agent_memory",
                "name": "Full Exec Test",
                "sample": "one",
                "endpoint": "https://llm.example.invalid/v1",
                "model": "FallbackModel",
                "max_tokens": 1024,
                "cutoff": 20,
                "cutoffs": [10, 20],
                "workers": 2,
                "backend_mode": "ephemeral-docker",
                "cache": {"llm": True, "embedding": False},
                "cache_scope": "shared_ro",
                "overrides": {"retriever.default.params.top_k": 30},
                "canonical_profile": {"base_preset": "minimal", "feature_packs": []},
                "sdk_profile": {"globals": {"schema_temporal_enabled": False}},
                "sut_source": {
                    "repo_url": "https://gitcode.com/fork/agent-memory.git",
                    "ref": "feat/custom",
                },
                "environment": {"backend_image": "mem-eval-backends:latest"},
            },
        },
    )

    captured_env: dict[str, str] = {}
    captured_suite: list[Path] = []

    class FakeBackend:
        host = "127.0.0.1"
        redis_port = 26379
        es_port = 29200
        milvus_port = 29530

        @staticmethod
        def env_overrides() -> dict[str, str]:
            return {
                "REDIS_PORT": "26379",
                "ES_URL": "http://127.0.0.1:29200",
                "ES_HOSTS": "http://127.0.0.1:29200",
                "MILVUS_LOW": "http://127.0.0.1:29530",
                "MILVUS_HIGH": "http://127.0.0.1:29530",
                "MINI8_EPHEMERAL_BACKEND": "1",
            }

    @contextmanager
    def fake_backend(cfg: dict, task_folder: Path):
        del cfg, task_folder
        yield FakeBackend()

    def fake_run(suite_path: Path, task_folder: Path, b: Path, s: Path) -> int:
        del b
        assert s == custom_co.resolve()
        captured_suite.append(suite_path)
        for key in (
            "MINI8_KIT",
            "MINI8_SUT",
            "MINI8_DATA",
            "MINI8_WORK",
            "MINI8_CACHE_DIR",
            "DAILY_BENCH_ROOT",
            "MINI8_BACKEND_MODE",
            "REDIS_PORT",
            "ES_URL",
            "MILVUS_LOW",
            "MINI8_SUT_REF",
        ):
            captured_env[key] = os.environ.get(key, "")
        _seed_task_report(task_folder, score=92.0)
        return 0

    fake_resolved = {
        "repo_url": "https://gitcode.com/fork/agent-memory.git",
        "repo_label": "fork/agent-memory",
        "ref": "feat/custom",
        "sut_branch": "feat/custom",
        "sut_mr": "",
        "commit": "b" * 40,
        "short_commit": "b" * 12,
        "subject": "custom",
        "is_official_main": False,
        "checkout_dir": str(custom_co),
        "deps_changed": False,
        "deps_warning": "",
    }

    with (
        patch(
            "mem_eval_workbench.daily.sut_source.prepare_sut_checkout", return_value=fake_resolved
        ),
        patch.object(task_executor, "_open_backend_context", side_effect=fake_backend),
        patch.object(task_executor, "_run_target_via_daily", side_effect=fake_run),
    ):
        rc = task_executor.execute_task(folder, bench=bench, sut=sut)

    assert rc == 0
    assert captured_env["MINI8_SUT"] == str(custom_co.resolve())
    assert captured_env["MINI8_DATA"] == str((bench / "datasets").resolve())
    assert captured_env["MINI8_WORK"] == str((bench / "env").resolve())
    assert captured_env["MINI8_CACHE_DIR"] == str((bench / "cache").resolve())
    assert captured_env["DAILY_BENCH_ROOT"] == str(bench.resolve())
    assert captured_env["MINI8_BACKEND_MODE"] == "external"
    assert captured_env["REDIS_PORT"] == "26379"
    assert captured_env["ES_URL"] == "http://127.0.0.1:29200"
    assert captured_env["MILVUS_LOW"] == "http://127.0.0.1:29530"
    assert captured_env["MINI8_SUT_REF"] == "feat/custom"

    suite_cfg = load_suite_config(captured_suite[0])
    target = suite_cfg.targets[0]
    assert target.subject_type == "agent_memory"
    assert target.cutoffs == (10, 20)
    assert target.primary_cutoff == 20
    assert target.qa_llm is not None and target.qa_llm.model == "QaModel"
    assert target.judge_llm is not None and target.judge_llm.model == "JudgeModel"
    assert target.cache.llm_cache_mode == "read-only"
    assert target.cache.embedding_cache_mode == "bypass"
    assert target.system_params["canonical_profile"]["base_preset"] == "minimal"
    assert target.system_params["overrides"]["retriever.default.params.top_k"] == 30
    assert "sdk_profile" in target.system_params


def test_task_executor_external_ports_and_competitor_dispatch(tmp_path: Path) -> None:
    from mem_eval_workbench.daily.suite_config import load_suite_config

    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    bench.mkdir()
    sut.mkdir()

    # 1) External ports for agent_memory
    ext_folder = root / ("e" * 32)
    ext_folder.mkdir(parents=True)
    task_store.write_json(
        ext_folder / "task.json",
        {
            "id": "e" * 32,
            "created": "2026-04-12T00:00:00+00:00",
            "status": "queued",
            "config": {
                "subject_id": "agent_memory",
                "name": "External Ports",
                "sample": "one",
                "endpoint": "https://llm.example.invalid/v1",
                "model": "DeepSeek-V4.1-Flash-1017",
                "max_tokens": 1024,
                "cutoff": 10,
                "workers": 1,
                "backend_mode": "external",
                "redis_port": 16501,
                "es_port": 19201,
                "milvus_port": 19541,
            },
        },
    )
    seen_ports: dict[str, str] = {}

    def capture_ext_env(suite_path: Path, task_folder: Path, b: Path, s: Path) -> int:
        del suite_path, b, s
        _seed_task_report(task_folder)
        for k in ("REDIS_PORT", "ES_URL", "ES_HOSTS", "MILVUS_LOW", "MILVUS_HIGH"):
            seen_ports[k] = os.environ.get(k, "")
        return 0

    with patch.object(task_executor, "_run_target_via_daily", side_effect=capture_ext_env):
        assert task_executor.execute_task(ext_folder, bench=bench, sut=sut) == 0
    assert seen_ports == {
        "REDIS_PORT": "16501",
        "ES_URL": "http://127.0.0.1:19201",
        "ES_HOSTS": "http://127.0.0.1:19201",
        "MILVUS_LOW": "http://127.0.0.1:19541",
        "MILVUS_HIGH": "http://127.0.0.1:19541",
    }

    # 2) Competitor subject_type & dispatch
    comp_folder = root / ("f" * 32)
    comp_folder.mkdir(parents=True)
    task_store.write_json(
        comp_folder / "task.json",
        {
            "id": "f" * 32,
            "created": "2026-04-12T00:00:00+00:00",
            "status": "queued",
            "config": {
                "subject_id": "resurface",
                "name": "Resurface Test",
                "sample": "one",
                "endpoint": "https://llm.example.invalid/v1",
                "model": "DeepSeek-V4.1-Flash-1017",
                "max_tokens": 1024,
                "cutoff": 50,
                "system_params": {"batch_size": 16},
            },
        },
    )
    calls: list[str] = []

    with (
        patch(
            "mem_eval_workbench.daily.run_target.prepare_target",
            side_effect=lambda *a, **kw: calls.append("prepare") or 0,
        ),
        patch(
            "mem_eval_workbench.daily.competitors.memory_run.run_competitor_memory",
            side_effect=lambda *a, **kw: calls.append("memory_run") or 0,
        ),
        patch(
            "mem_eval_workbench.daily.competitors.score.score_competitor",
            side_effect=lambda *a, **kw: (
                calls.append("score") or _seed_task_report(comp_folder) or 0
            ),
        ),
        patch(
            "mem_eval_workbench.daily.run_target.run_target",
            side_effect=AssertionError("must not call run_target"),
        ),
    ):
        rc = task_executor.execute_task(comp_folder, bench=bench, sut=sut)

    assert rc == 0
    assert calls == ["prepare", "memory_run", "score"]
    comp_suite = load_suite_config(comp_folder / "suite.yml")
    enabled_targets = [t for t in comp_suite.targets if t.enabled]
    assert len(enabled_targets) == 1
    assert enabled_targets[0].subject_type == "competitor"
    assert enabled_targets[0].subject_id == "resurface"
    assert enabled_targets[0].system_params["adapter"] == "Resurface"
