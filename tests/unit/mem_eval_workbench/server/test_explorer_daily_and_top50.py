"""Tests for daily/weekly Explorer discovery and full Top-50 recalled context loading."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from mem_eval.engine.launcher.manifest import query_result_path
from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.server.services import explorer_daily

_SCOPE = {
    "org": "eval:weekly-run:locomo_refined",
    "space": "",
    "user": "conv-26",
    "agent": "",
    "session": "",
}
_ALLOC = {
    "schema_version": 1,
    "memory_store_id": "2" * 64,
    "run_id": "weekly-run",
    "sample_id": 1,
    "sample_attempt": 1,
    "purpose": "canonical_history_build",
    "method_fingerprint": "e" * 64,
    "created_at": "2026-12-21T01:30:00+00:00",
    "scope": _SCOPE,
    "redis": {
        "url_identity": "redis://127.0.0.1:6399/14",
        "database": 14,
        "scope_prefix": "eval_weekly-run_locomo_refined:_:conv-26:_:_:",
    },
    "elasticsearch": {"endpoint_identity": "http://127.0.0.1:9299", "indexes": ["i0", "i1", "i2"]},
    "milvus": {"uri_identity": "http://127.0.0.1:19599", "collections": ["c0", "c1", "c2"]},
}
_XHR = {"Origin": "http://127.0.0.1:8744", "X-Requested-With": "XMLHttpRequest"}


def _write(path: Path, doc: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _seed_weekly_batch(reports_root: Path, *, with_full_results: bool = True) -> tuple[str, str]:
    batch_id = "2026-12-21_09-29-21"
    run_name = "agent_memory__baseline_top50"
    store_hash = "a" * 64
    batch_dir = reports_root / batch_id
    run_dir = batch_dir / run_name

    _write(
        batch_dir / ".console-suite" / "suite.json",
        {
            "batch_id": batch_id,
            "trigger_source": "routine",
            "routine_plan": "weekly_locomo",
            "trigger": "manual",
            "question_count": 1382,
            "started_at": "2026-12-21T01:29:21+00:00",
            "resolved_code": {
                "agent_memory": {
                    "ref": "mem2.0",
                    "commit": "de03b12ed6ebf80b691b6b3b15f5a489506bd611",
                    "short_commit": "de03b12ed6eb",
                }
            },
        },
    )
    _write(
        batch_dir / "daily-suite-index.json",
        {
            "reports": [
                {
                    "target_id": run_name,
                    "output_dir": run_name,
                    "status": "succeeded",
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "config_group": "baseline_top50",
                    "primary_cutoff": 50,
                    "succeeded_questions": 1382,
                    "planned_questions": 1382,
                    "overall_mean_score_percent": 93.56,
                }
            ]
        },
    )
    (batch_dir / "daily-trigger.log").write_text("weekly run line 1\nweekly run line 2\n", "utf-8")

    # Competitor target in the same batch must be excluded from Agent Memory Explorer.
    _write(batch_dir / "mnemotree__default_top50" / "daily_eval_report.json", {"schema_version": 1})

    _write(run_dir / "mini8-run.json", {"run_id": "weekly-run", "primary_cutoff": 50})
    units = [
        (
            {
                "id": f"u-{i}",
                "scope": _SCOPE,
                "tier": "semantic",
                "layers": {"l0": f"layered-l0 summary {i}", "l1": f"layered-l1 overview {i}"},
                "segments": [{"content": f"segment-alpha body {i}" if i == 40 else f"seg {i}"}],
                "temporal": {"t_event": "2024-06-15T09:00:00+00:00" if i == 40 else ""},
            }
            if i > 35
            else {
                "id": f"u-{i}",
                "scope": _SCOPE,
                "tier": "episodic",
                "layers": {"l0": f"memory unit {i}", "l1": ""},
                "segments": [{"content": f"episodic detail {i}"}],
            }
        )
        for i in range(1, 51)
    ]
    _write(
        run_dir / "artifacts" / "canonical" / "history-builds" / f"{store_hash}.json",
        {
            "schema_version": 1,
            "history_id": "conv-26",
            "source_id": "locomo_refined",
            "sample_id": 1,
            "persisted_unit_count": len(units),
            "persisted_units": units,
            "allocation": _ALLOC,
            "query_ids": ["conv-26#q0001"],
        },
    )
    # Report only stores truncated Top-5 contexts (passed question), with rank #23 gold appended.
    truncated_ctxs = [
        {"rank": i, "unit_id": f"u-{i}", "score": 0.9 - i * 0.01, "content": f"mem {i}"}
        for i in range(1, 6)
    ] + [
        {"rank": 23, "unit_id": "u-23", "score": 0.67, "content": "gold mem 23", "is_gold": True},
    ]
    _write(
        run_dir / "daily_eval_report.json",
        {
            "schema_version": 1,
            "1_test_subject": {"subject_id": "agent_memory", "subject_name": "Agent Memory"},
            "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
            "3_question_results_and_accuracy": {
                "primary_cutoff": 50,
                "questions": [
                    {
                        "index": 1,
                        "query_id": "conv-26#q0001",
                        "history_id": "conv-26",
                        "source_id": "locomo_refined",
                        "dataset_name": "LoCoMo Refined",
                        "top_k": 50,
                        "status": "succeeded",
                        "score": 1.0,
                        "passed": True,
                        "question": "Where did Alice go?",
                        "reference_answers": ["Paris"],
                        "model_answer": "Paris",
                        "retrieved_contexts": truncated_ctxs,
                    }
                ],
            },
        },
    )
    (run_dir / "daily_eval_report.html").write_text("<html>report</html>", encoding="utf-8")

    if with_full_results:
        full_ctxs = [
            {
                "rank": i,
                "unit_id": f"u-{i}",
                "score": round(0.95 - i * 0.01, 4),
                "timestamp": "2023-05-25T10:00:00+00:00",
                "speaker": "Alice",
                "content": f"Full recalled memory content #{i}",
            }
            for i in range(1, 51)
        ]
        _write(
            run_dir / "artifacts" / query_result_path("conv-26#q0001"),
            {
                "schema_version": 4,
                "query_id": "conv-26#q0001",
                "history_id": "conv-26",
                "cutoffs": {"50": {"evaluation": {"status": "succeeded"}}},
                "retrieved_contexts": full_ctxs,
            },
        )
    return explorer_daily.daily_explorer_id(batch_id, run_name), store_hash


def test_explorer_discovers_weekly_batch_and_returns_full_top50_recalls(tmp_path: Path) -> None:
    bench = tmp_path / "bench"
    reports = bench / "reports"
    tasks_root = tmp_path / "tasks"
    sut = tmp_path / "sut"
    reports.mkdir(parents=True)
    tasks_root.mkdir(parents=True)
    sut.mkdir(parents=True)

    weekly_id, store_hash = _seed_weekly_batch(reports, with_full_results=True)
    cfg = WorkbenchConfig(
        bench=bench, sut=sut, root=tasks_root, daily_reports=reports, enable_scheduler=False
    )
    with TestClient(create_app(cfg), base_url="http://127.0.0.1:8744") as client:
        cat = client.get("/api/explorer").raise_for_status().json()
        assert len(cat["tasks"]) == 1
        entry = cat["tasks"][0]
        assert entry["id"] == weekly_id
        assert entry["routine_plan"] == "weekly_locomo"
        assert entry["daily_batch_id"] == "2026-12-21_09-29-21"
        assert entry["commit"] == "de03b12ed6eb"
        assert entry["score"] == 93.56
        assert entry["report_url"] == (
            "/daily-reports/2026-12-21_09-29-21/agent_memory__baseline_top50/daily_eval_report.html"
        )

        # resolve-report resolves daily/weekly runs and rejects traversal attempts.
        resolved = (
            client.get(
                "/api/explorer/resolve-report",
                params={"date": "2026-12-21_09-29-21", "run": "agent_memory__baseline_top50"},
            )
            .raise_for_status()
            .json()
        )
        assert resolved["task_id"] == weekly_id
        bad_resolve = (
            client.get(
                "/api/explorer/resolve-report",
                params={"date": "../etc", "run": "passwd"},
            )
            .raise_for_status()
            .json()
        )
        assert bad_resolve["task_id"] is None

        # Stores, questions catalog, snapshot list, logs, and full Top-50 recalls all work.
        stores = client.get(f"/api/explorer/{weekly_id}/stores").raise_for_status().json()
        assert len(stores["stores"]) == 1
        assert stores["stores"][0]["id"] == store_hash
        assert stores["has_logs"] is True

        q_res = (
            client.post(
                f"/api/explorer/{weekly_id}/{store_hash}/questions",
                json={"scope": _SCOPE},
                headers=_XHR,
            )
            .raise_for_status()
            .json()
        )
        assert q_res["total"] == 1
        ctxs = q_res["items"][0]["retrieved_contexts"]
        assert len(ctxs) == 50
        assert ctxs[0]["rank"] == 1
        assert ctxs[49]["rank"] == 50
        assert ctxs[22]["unit_id"] == "u-23"
        assert ctxs[22]["is_gold"] is True
        assert ctxs[22]["exists_in_snapshot"] is True
        assert ctxs[0]["is_gold"] is False

        snap = (
            client.post(
                f"/api/explorer/{weekly_id}/{store_hash}/list",
                json={"scope": _SCOPE, "limit": 10, "offset": 0},
                headers=_XHR,
            )
            .raise_for_status()
            .json()
        )
        assert snap["total"] == 50
        assert snap["count"] == 50
        assert snap["total_count"] == 50
        assert len(snap["items"]) == 10

        # Verify offset pagination, filters.tier, and layers/segments/temporal keyword search.
        snap_p2 = (
            client.post(
                f"/api/explorer/{weekly_id}/{store_hash}/list",
                json={
                    "scope": _SCOPE,
                    "limit": 20,
                    "offset": 20,
                    "filters": {"field": "tier", "op": "eq", "value": "episodic"},
                },
                headers=_XHR,
            )
            .raise_for_status()
            .json()
        )
        assert snap_p2["count"] == 35
        assert snap_p2["total_count"] == 50
        assert len(snap_p2["items"]) == 15
        assert all(u["tier"] == "episodic" for u in snap_p2["items"])

        snap_sem = (
            client.post(
                f"/api/explorer/{weekly_id}/{store_hash}/list",
                json={
                    "scope": _SCOPE,
                    "limit": 20,
                    "offset": 0,
                    "filters": {"field": "tier", "op": "eq", "value": "semantic"},
                    "query": "layered-l0 segment-alpha 2024-06-15",
                },
                headers=_XHR,
            )
            .raise_for_status()
            .json()
        )
        assert snap_sem["count"] == 1
        assert snap_sem["total_count"] == 50
        assert snap_sem["items"][0]["id"] == "u-40"

        logs = client.get(f"/api/explorer/{weekly_id}/logs-only/logs").raise_for_status().json()
        assert "weekly run line 2" in logs["text"]


def test_explorer_falls_back_to_report_contexts_and_deduplicates_console_mirrors(
    tmp_path: Path,
) -> None:
    bench = tmp_path / "bench"
    reports = bench / "reports"
    tasks_root = tmp_path / "tasks"
    sut = tmp_path / "sut"
    reports.mkdir(parents=True)
    tasks_root.mkdir(parents=True)
    sut.mkdir(parents=True)

    weekly_id, store_hash = _seed_weekly_batch(reports, with_full_results=False)
    cfg = WorkbenchConfig(
        bench=bench, sut=sut, root=tasks_root, daily_reports=reports, enable_scheduler=False
    )
    with TestClient(create_app(cfg), base_url="http://127.0.0.1:8744") as client:
        q_res = (
            client.post(
                f"/api/explorer/{weekly_id}/{store_hash}/questions",
                json={"scope": _SCOPE},
                headers=_XHR,
            )
            .raise_for_status()
            .json()
        )
        # Without query-results/, falls back cleanly to the 6 contexts saved in daily_eval_report.
        assert len(q_res["items"][0]["retrieved_contexts"]) == 6

    # Adding a legacy console-tasks mirror for the same batch+target deduplicates catalog entries.
    legacy_id = "f" * 32
    _write(
        tasks_root / legacy_id / "task.json",
        {
            "id": legacy_id,
            "created": "2026-12-21T01:29:21+00:00",
            "status": "succeeded",
            "daily_batch_id": "2026-12-21_09-29-21",
            "daily_target_id": "agent_memory__baseline_top50",
            "config": {"name": "Legacy Mirror", "subject_id": "agent_memory", "cutoff": 50},
        },
    )
    with TestClient(create_app(cfg), base_url="http://127.0.0.1:8744") as client:
        cat = client.get("/api/explorer").raise_for_status().json()
        assert [t["id"] for t in cat["tasks"]] == [legacy_id]
