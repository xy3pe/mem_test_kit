"""Unit tests for the running-task Inspector: live question index, live progress, large builds."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from mem_eval.engine.launcher.manifest import query_artifact_path, query_result_path
from mem_eval_workbench.server.services import explorer_service

_SCOPE = {"org": "eval:run-live:personamem", "space": "", "user": "76", "agent": "", "session": ""}
_ALLOC = {
    "schema_version": 1,
    "memory_store_id": "1" * 64,
    "run_id": "run-live",
    "sample_id": 34,
    "sample_attempt": 1,
    "purpose": "canonical_history_build",
    "method_fingerprint": "f" * 64,
    "created_at": "2026-12-11T07:53:55+00:00",
    "scope": _SCOPE,
    "redis": {
        "url_identity": "redis://127.0.0.1:6399/14",
        "database": 14,
        "scope_prefix": "eval_run-live_personamem:_:76:_:_:",
    },
    "elasticsearch": {"endpoint_identity": "http://127.0.0.1:9299", "indexes": ["i0", "i1", "i2"]},
    "milvus": {"uri_identity": "http://127.0.0.1:19599", "collections": ["c0", "c1", "c2"]},
}


def _write(path: Path, doc: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _running_task(root: Path, task_id: str, store_hash: str) -> Path:
    folder = root / task_id
    run = folder / "run"
    task = {
        "id": task_id,
        "created": "2026-12-11T07:46:03+00:00",
        "status": "running",
        "planned": 3,
        "completed": 0,
        "config": {"name": "Live Task", "subject_id": "agent_memory", "cutoff": 50},
    }
    _write(folder / "task.json", task)
    _write(run / "mini8-run.json", {"run_id": "run-live"})
    padding = [
        {"id": f"u-{i}", "scope": _SCOPE, "tier": "episodic", "content": "x" * 400}
        for i in range(400)
    ]
    # Production layout: allocation is written after the large persisted_units array.
    build = {
        "schema_version": 1,
        "history_id": "76",
        "source_id": "personamem",
        "sample_id": 34,
        "persisted_units": padding,
        "allocation": _ALLOC,
        "query_ids": ["persona:76:query:1", "persona:76:query:2"],
    }
    _write(run / "artifacts" / "canonical" / "history-builds" / f"{store_hash}.json", build)
    artifacts = run / "artifacts"
    for qid, question in (
        ("persona:76:query:1", "Which drink?"),
        ("persona:76:query:2", "Which game?"),
        ("persona:76:query:3", "Which city?"),
    ):
        _write(
            artifacts / query_artifact_path(qid),
            {
                "history_id": "76",
                "source_id": "personamem",
                "query": {
                    "query_id": qid,
                    "question": question,
                    "evaluation": {"reference_answers": ["A"]},
                },
            },
        )
    for qid, passed in (("persona:76:query:1", True), ("persona:76:query:2", False)):
        _write(
            artifacts / query_result_path(qid),
            {
                "schema_version": 4,
                "query_id": qid,
                "history_id": "76",
                "cutoffs": {
                    "50": {
                        "answer": {"answer": "A" if passed else "D"},
                        "judge": {"passed": passed, "rationale": "r"},
                        "evaluation": {
                            "query_id": qid,
                            "source_id": "personamem",
                            "status": "succeeded",
                            "primary_metric_value": 1.0 if passed else 0.0,
                        },
                    }
                },
                "retrieved_contexts": [{"rank": 1, "unit_id": "u-1", "score": 0.5, "content": "c"}],
            },
        )
    db = run / "runtime" / "run_store.sqlite3"
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE evaluation_jobs (kind TEXT, status TEXT)")
        conn.executemany(
            "INSERT INTO evaluation_jobs VALUES (?, ?)",
            [("query_eval", "succeeded"), ("query_eval", "succeeded"), ("query_eval", "queued")],
        )
    return folder


def test_running_task_exposes_live_questions_progress_and_large_build_allocation(
    tmp_path: Path,
) -> None:
    task_id, store_hash = "c" * 32, "d" * 64
    folder = _running_task(tmp_path, task_id, store_hash)
    build_file = folder / "run/artifacts/canonical/history-builds" / f"{store_hash}.json"
    assert build_file.stat().st_size > 128 * 1024

    catalog = explorer_service.task_catalog(tmp_path)
    assert catalog[0]["completed"] == 2

    qs = explorer_service.task_questions_catalog(folder)
    assert qs["has_report"] is False
    assert qs["live"] is True
    assert qs["total"] == 2
    store = qs["stores"][0]
    assert store["has_allocation"] is True
    assert store["scope"] == _SCOPE
    assert store["question_count"] == 2
    assert store["failed_count"] == 1
    by_qid = {item["query_id"]: item for item in qs["items"]}
    assert by_qid["persona:76:query:1"]["question"] == "Which drink?"
    assert by_qid["persona:76:query:1"]["passed"] is True
    assert by_qid["persona:76:query:2"]["failed"] is True
    assert all(item["store_id"] == store_hash for item in qs["items"])
    assert len({item["index"] for item in qs["items"]}) == 2

    detail = explorer_service.task_read(folder, store_hash, "questions", {"scope": _SCOPE})
    assert detail["count"] == 2
    first = next(i for i in detail["items"] if i["query_id"] == "persona:76:query:1")
    assert first["reference_answers"] == ["A"]
    assert first["retrieved_contexts"][0]["exists_in_snapshot"] is True

    qid3 = "persona:76:query:3"
    result3 = folder / "run" / "artifacts" / query_result_path(qid3)
    _write(
        result3,
        {
            "query_id": qid3,
            "history_id": "76",
            "cutoffs": {"50": {"evaluation": {"status": "failed"}, "error": "timeout"}},
        },
    )
    refreshed = explorer_service.task_questions_catalog(folder)
    assert refreshed["total"] == 3
