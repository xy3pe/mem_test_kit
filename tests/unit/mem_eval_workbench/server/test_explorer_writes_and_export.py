"""Tests for Explorer write-trace API, evidence snippet annotation, and streaming JSON export."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from mem_eval.engine.launcher.manifest import query_result_path
from mem_eval_workbench.server import WorkbenchConfig, create_app

_SCOPE = {
    "org": "eval:exp-run:locomo",
    "space": "default",
    "user": "conv-1",
    "agent": "",
    "session": "",
}
_ALLOC = {
    "schema_version": 1,
    "memory_store_id": "9" * 64,
    "run_id": "exp-run",
    "sample_id": 1,
    "sample_attempt": 1,
    "purpose": "canonical_history_build",
    "method_fingerprint": "f" * 64,
    "created_at": "2026-12-21T02:00:00+00:00",
    "scope": _SCOPE,
    "redis": {
        "url_identity": "redis://127.0.0.1:6399/14",
        "database": 14,
        "scope_prefix": "eval_exp-run_locomo:default:conv-1:_:_:",
    },
    "elasticsearch": {
        "endpoint_identity": "http://127.0.0.1:9299",
        "indexes": ["idx_s0", "idx_s1", "idx_s2"],
    },
    "milvus": {
        "uri_identity": "http://127.0.0.1:19599",
        "collections": ["col_s0", "col_s1", "col_s2"],
    },
}
_XHR = {"Origin": "http://127.0.0.1:8744", "X-Requested-With": "XMLHttpRequest"}


def _write(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _seed_console_task(tasks_root: Path, *, with_raw_history: bool = True) -> tuple[str, str]:
    task_id = "c" * 32
    store_hash = "d" * 64
    folder = tasks_root / task_id
    run_dir = folder / "run"

    _write(
        folder / "task.json",
        {
            "id": task_id,
            "name": "Agent Memory · Write & Export Test",
            "status": "succeeded",
            "created": "2026-12-21T02:00:00+00:00",
            "cutoff": 50,
            "commit": "abc123456789",
            "sut_ref": "mem2.0",
            "config": {"subject_id": "agent_memory", "cutoff": 50},
        },
    )
    _write(run_dir / "mini8-run.json", {"run_id": "exp-run", "primary_cutoff": 50})

    units = [
        {
            "id": "u-1",
            "scope": _SCOPE,
            "tier": "episodic",
            "lifecycle": "active",
            "layers": {"l0": "Alice moved to Lisbon in May 2023", "l1": "Relocation fact"},
            "segments": [{"content": "Alice moved to Lisbon in May 2023."}],
            "temporal": {"t_event": "2023-05-08T13:56:00+00:00"},
            "tags": ["relocation"],
            "system_metadata": {"internal_blob": "should_be_omitted"},
            "hierarchy": {"parent_id": "root"},
        },
        {
            "id": "u-2",
            "scope": _SCOPE,
            "tier": "semantic",
            "lifecycle": "active",
            "layers": {"l0": "Alice loves ceramic pottery", "l1": ""},
            "segments": [{"content": "Alice practices ceramic pottery on weekends."}],
            "temporal": {"t_event": "2023-05-09T10:00:00+00:00"},
            "tags": ["hobby"],
        },
    ]
    _write(
        run_dir / "artifacts" / "canonical" / "history-builds" / f"{store_hash}.json",
        {
            "schema_version": 1,
            "history_id": "conv-1",
            "source_id": "locomo",
            "sample_id": 1,
            "add_infer": True,
            "seeded_event_count": 4,
            "allocation": _ALLOC,
            "key2ids": {"D1:1": ["u-1"], "D1:2": [], "D2:1": ["u-2"]},
            "key_sessions": {"D1:1": ["D1"], "D1:2": ["D1"], "D1:3": ["D1"], "D2:1": ["D2"]},
            "failed_adds": [
                {
                    "event_id": "D1:3",
                    "error_type": "ValidationError",
                    "reason": "empty_extract_payload",
                }
            ],
            "persisted_unit_count": len(units),
            "persisted_units": units,
            "observer": {
                "schema_version": 2,
                "extractions": [
                    {"context": {"seed_key": "D1:1"}, "added": ["u-1"]},
                    {"context": {"seed_key": "D1:3"}, "rejected": True},
                ],
                "stages": [
                    {"context": {"seed_key": "D1:1"}, "stage": "persist", "ms": 12.5},
                ],
            },
        },
    )
    if with_raw_history:
        _write(
            run_dir / "artifacts" / "canonical" / "histories" / f"{store_hash}.json",
            {
                "schema_version": 1,
                "source_id": "locomo",
                "sample_id": 1,
                "history": {
                    "history_id": "conv-1",
                    "events": [
                        {
                            "event_id": "D1:1",
                            "session_id": "D1",
                            "turn_id": "1",
                            "role": "user",
                            "timestamp": "2023-05-08T13:56:00+00:00",
                            "content": "I just moved to Lisbon this week!",
                        },
                        {
                            "event_id": "D1:2",
                            "session_id": "D1",
                            "turn_id": "2",
                            "role": "assistant",
                            "timestamp": "2023-05-08T13:57:00+00:00",
                            "content": "That sounds wonderful!",
                        },
                        {
                            "event_id": "D1:3",
                            "session_id": "D1",
                            "turn_id": "3",
                            "role": "user",
                            "timestamp": "2023-05-08T13:58:00+00:00",
                            "content": "My studio address is Rua Augusta 42.",
                        },
                        {
                            "event_id": "D2:1",
                            "session_id": "D2",
                            "turn_id": "1",
                            "role": "user",
                            "timestamp": "2023-05-09T10:00:00+00:00",
                            "content": "I started taking ceramic pottery lessons.",
                        },
                    ],
                },
            },
        )

    long_content = "Long lossless retrieved context " + ("x" * 950)
    _write(
        run_dir / "artifacts" / query_result_path("conv-1#q0001"),
        {
            "query_id": "conv-1#q0001",
            "retrieved_contexts": [
                {
                    "rank": 1,
                    "unit_id": "u-1",
                    "score": 0.91,
                    "timestamp": "2023-05-08T13:56:00+00:00",
                    "speaker": "user",
                    "content": long_content,
                },
                {
                    "rank": 2,
                    "unit_id": "u-missing",
                    "score": 0.52,
                    "timestamp": "",
                    "speaker": "user",
                    "content": "deleted unit context",
                },
            ],
        },
    )

    _write(
        run_dir / "daily_eval_report.json",
        {
            "schema_version": 1,
            "3_question_results_and_accuracy": {
                "primary_cutoff": 50,
                "questions": [
                    {
                        "index": 1,
                        "query_id": "conv-1#q0001",
                        "history_id": "conv-1",
                        "source_id": "locomo",
                        "question": "Where did Alice move and what is her hobby?",
                        "reference_answers": ["Lisbon and ceramic pottery"],
                        "model_answer": "Lisbon",
                        "passed": False,
                        "score": 0.0,
                        "top_k": 50,
                        "diagnosis": {
                            "code": "missing_write",
                            "label": "未写入",
                            "reason": "D1:3 rejected",
                        },
                        "evidence_check": {
                            "gold_total": 3,
                            "persisted_hits": 2,
                            "retrieved_hits": 1,
                            "gold_items": [
                                {
                                    "kind": "event",
                                    "event_id": "D1:1",
                                    "session_id": "D1",
                                    "timestamp": "2023-05-08T13:56:00+00:00",
                                    "text": "I just moved to Lisbon this week!",
                                    "persisted_in_store": True,
                                    "retrieved_in_top_k": True,
                                    "retrieved_rank": 1,
                                    "persisted_snippets": [
                                        {
                                            "unit_id": "u-1",
                                            "timestamp": "2023-05-08T13:56:00+00:00",
                                            "content": "Alice moved to Lisbon in May 2023",
                                        },
                                        {
                                            "unit_id": "u-gone",
                                            "timestamp": "",
                                            "content": "stale snippet",
                                        },
                                    ],
                                },
                                {
                                    "kind": "event",
                                    "event_id": "D1:3",
                                    "session_id": "D1",
                                    "timestamp": "2023-05-08T13:58:00+00:00",
                                    "text": "My studio address is Rua Augusta 42.",
                                    "persisted_in_store": False,
                                    "retrieved_in_top_k": False,
                                    "persisted_snippets": [],
                                },
                                {
                                    "kind": "session",
                                    "event_id": "",
                                    "session_id": "D2",
                                    "timestamp": "2023-05-09T10:00:00+00:00",
                                    "text": "session D2 summary",
                                    "persisted_in_store": True,
                                    "retrieved_in_top_k": False,
                                    "persisted_snippets": [],
                                },
                            ],
                        },
                        "retrieved_contexts": [
                            {
                                "rank": 1,
                                "unit_id": "u-1",
                                "score": 0.91,
                                "content": "short report snippet",
                                "is_gold": True,
                            }
                        ],
                    },
                    {
                        "index": 2,
                        "query_id": "conv-missing#q0001",
                        "history_id": "conv-missing",
                        "source_id": "locomo",
                        "question": "Question from failed build",
                        "reference_answers": ["unknown"],
                        "model_answer": "",
                        "passed": False,
                        "score": 0.0,
                    },
                ],
            },
        },
    )
    return task_id, store_hash


def _make_client(tmp_path: Path) -> tuple[TestClient, Path, Path]:
    bench = tmp_path / "bench"
    tasks_root = tmp_path / "tasks"
    reports_root = bench / "reports"
    sut = tmp_path / "sut"
    tasks_root.mkdir(parents=True, exist_ok=True)
    reports_root.mkdir(parents=True, exist_ok=True)
    sut.mkdir(parents=True, exist_ok=True)
    cfg = WorkbenchConfig(
        bench=bench,
        sut=sut,
        root=tasks_root,
        daily_reports=reports_root,
        enable_scheduler=False,
    )
    return TestClient(create_app(cfg), base_url="http://127.0.0.1:8744"), tasks_root, reports_root


def test_questions_annotates_persisted_snippets_and_writes_api(tmp_path: Path) -> None:
    client, tasks_root, _ = _make_client(tmp_path)
    task_id, store_id = _seed_console_task(tasks_root, with_raw_history=True)

    # 1. questions endpoint enriches persisted_snippets with exists_in_snapshot
    q_res = client.post(
        f"/api/explorer/{task_id}/{store_id}/questions",
        json={"scope": _SCOPE},
        headers=_XHR,
    )
    assert q_res.status_code == 200
    snips = q_res.json()["items"][0]["evidence_check"]["gold_items"][0]["persisted_snippets"]
    assert snips[0]["unit_id"] == "u-1" and snips[0]["exists_in_snapshot"] is True
    assert snips[1]["unit_id"] == "u-gone" and snips[1]["exists_in_snapshot"] is False

    # 2. writes endpoint merges histories + history-builds + observer + failed_adds
    w_all = client.post(
        f"/api/explorer/{task_id}/{store_id}/writes",
        json={
            "scope": _SCOPE,
            "offset": 0,
            "limit": 20,
            "status": "all",
            "gold_event_ids": ["D1:1", "D1:3"],
            "gold_session_ids": ["D2"],
        },
        headers=_XHR,
    )
    assert w_all.status_code == 200
    body = w_all.json()
    assert body["has_raw_history"] is True
    assert body["add_infer"] is True
    assert body["counts"] == {"all": 4, "persisted": 2, "unmapped": 1, "rejected": 1, "gold": 3}
    assert body["count"] == 4
    assert body["total_count"] == 4
    assert body["items"][0]["event_id"] == "D1:1"
    assert body["items"][0]["status"] == "persisted"
    assert body["items"][0]["is_gold"] is True
    assert body["items"][0]["persisted_units"][0]["id"] == "u-1"
    assert len(body["items"][0]["observer_events"]) == 2
    assert body["items"][2]["event_id"] == "D1:3"
    assert body["items"][2]["status"] == "rejected"
    assert body["items"][2]["rejection"]["reason"] == "empty_extract_payload"

    # 3. Filter by status + keyword + pagination
    for status_name, expected_eids in (
        ("persisted", ["D1:1", "D2:1"]),
        ("unmapped", ["D1:2"]),
        ("rejected", ["D1:3"]),
        ("gold", ["D1:1", "D1:3", "D2:1"]),
    ):
        res = client.post(
            f"/api/explorer/{task_id}/{store_id}/writes",
            json={
                "scope": _SCOPE,
                "status": status_name,
                "gold_event_ids": ["D1:1", "D1:3"],
                "gold_session_ids": ["D2"],
            },
            headers=_XHR,
        )
        assert res.status_code == 200
        assert [it["event_id"] for it in res.json()["items"]] == expected_eids

    q_search = client.post(
        f"/api/explorer/{task_id}/{store_id}/writes",
        json={"scope": _SCOPE, "query": "ceramic pottery"},
        headers=_XHR,
    )
    assert q_search.status_code == 200
    assert [it["event_id"] for it in q_search.json()["items"]] == ["D2:1"]

    paged = client.post(
        f"/api/explorer/{task_id}/{store_id}/writes",
        json={"scope": _SCOPE, "offset": 1, "limit": 2},
        headers=_XHR,
    )
    assert paged.status_code == 200
    assert paged.json()["count"] == 4
    assert [it["event_id"] for it in paged.json()["items"]] == ["D1:2", "D1:3"]

    # 4. Rejects forged scope and invalid status
    bad_scope = client.post(
        f"/api/explorer/{task_id}/{store_id}/writes",
        json={"scope": {**_SCOPE, "user": "forged"}},
        headers=_XHR,
    )
    assert bad_scope.status_code == 400
    bad_status = client.post(
        f"/api/explorer/{task_id}/{store_id}/writes",
        json={"scope": _SCOPE, "status": "bogus"},
        headers=_XHR,
    )
    assert bad_status.status_code == 400


def test_writes_fallback_when_raw_history_missing(tmp_path: Path) -> None:
    client, tasks_root, _ = _make_client(tmp_path)
    task_id, store_id = _seed_console_task(tasks_root, with_raw_history=False)

    res = client.post(
        f"/api/explorer/{task_id}/{store_id}/writes",
        json={"scope": _SCOPE},
        headers=_XHR,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["has_raw_history"] is False
    assert body["counts"]["all"] == 4
    assert body["counts"]["rejected"] == 1
    by_eid = {it["event_id"]: it for it in body["items"]}
    assert by_eid["D1:1"]["session_id"] == "D1"
    assert by_eid["D1:1"]["persisted_units"][0]["id"] == "u-1"
    assert by_eid["D1:3"]["status"] == "rejected"


def test_streaming_export_sample_and_task_with_redaction_and_errors(tmp_path: Path) -> None:
    client, tasks_root, _ = _make_client(tmp_path)
    task_id, store_id = _seed_console_task(tasks_root, with_raw_history=True)

    # 1. Single-sample export
    s_res = client.get(f"/api/explorer/{task_id}/stores/{store_id}/export.json")
    assert s_res.status_code == 200
    assert "application/json" in s_res.headers["content-type"]
    assert f'filename="mem-eval-{task_id[:8]}-conv-1.json"' in s_res.headers["content-disposition"]
    assert s_res.headers["cache-control"] == "no-store"
    assert s_res.headers["x-content-type-options"] == "nosniff"
    raw_text = s_res.text
    for secret in ("127.0.0.1:6399", "127.0.0.1:9299", "127.0.0.1:19599", "scope_prefix"):
        assert secret not in raw_text

    doc = json.loads(raw_text)
    assert doc["schema_version"] == 1
    assert doc["export_scope"] == "sample"
    assert doc["include_observer"] is False
    assert doc["task"]["task_id"] == task_id
    assert doc["summary"]["sample_count"] == 1
    assert doc["summary"]["question_count"] == 1
    assert doc["summary"]["failed_question_count"] == 1
    assert doc["summary"]["unmatched_question_count"] == 0
    assert len(doc["samples"]) == 1
    sample = doc["samples"][0]
    assert sample["scope"] == _SCOPE
    assert sample["memory_writes"]["has_raw_history"] is True
    assert len(sample["memory_writes"]["input_events"]) == 4
    assert len(sample["memory_writes"]["persisted_units"]) == 2
    assert sample["memory_writes"]["failed_add_count"] == 1
    # Slim defaults: omit heavy observer trace and redundant per-unit shell keys
    assert "observer" not in sample["memory_writes"]
    assert sample["memory_writes"]["observer_summary"]["extraction_count"] == 2
    assert sample["memory_writes"]["observer_summary"]["stage_count"] == 1
    u0 = sample["memory_writes"]["persisted_units"][0]
    assert "scope" not in u0 and "system_metadata" not in u0 and "hierarchy" not in u0
    assert u0["layers"]["l0"] == "Alice moved to Lisbon in May 2023"

    # Opt-in include_observer=1 restores full observer trace
    obs_res = client.get(
        f"/api/explorer/{task_id}/stores/{store_id}/export.json?include_observer=1"
    )
    assert obs_res.status_code == 200
    obs_doc = obs_res.json()
    assert obs_doc["include_observer"] is True
    assert len(obs_doc["samples"][0]["memory_writes"]["observer"]["extractions"]) == 2
    q = sample["queries"][0]
    assert len(q["retrieved_contexts"]) == 2
    assert len(q["retrieved_contexts"][0]["content"]) > 900  # lossless, not truncated to 800
    assert q["retrieved_contexts"][0]["exists_in_snapshot"] is True
    assert q["retrieved_contexts"][1]["exists_in_snapshot"] is False
    ev_writes = q["evidence_writes"]
    assert len(ev_writes) == 3
    assert ev_writes[0]["event_id"] == "D1:1"
    assert ev_writes[0]["persisted_in_store"] is True
    assert ev_writes[0]["persisted_units"][0]["l0"] == "Alice moved to Lisbon in May 2023"
    assert ev_writes[1]["event_id"] == "D1:3"
    assert ev_writes[1]["persisted_in_store"] is False
    assert ev_writes[1]["rejected"]["reason"] == "empty_extract_payload"
    assert ev_writes[2]["kind"] == "session"
    assert ev_writes[2]["session_id"] == "D2"
    assert ev_writes[2]["persisted_units"][0]["id"] == "u-2"

    # 2. Full-task export includes unmatched_queries (zero dropped questions)
    t_res = client.get(f"/api/explorer/{task_id}/export.json")
    assert t_res.status_code == 200
    assert f'filename="mem-eval-{task_id[:8]}-all.json"' in t_res.headers["content-disposition"]
    tdoc = t_res.json()
    assert tdoc["export_scope"] == "task"
    assert tdoc["summary"]["question_count"] == 2
    assert tdoc["summary"]["unmatched_question_count"] == 1
    assert tdoc["unmatched_queries"][0]["query_id"] == "conv-missing#q0001"

    # 3. Invalid IDs return standard JSON 404 before streaming
    assert client.get(f"/api/explorer/{'z' * 32}/export.json").status_code == 404
    assert client.get(f"/api/explorer/{task_id}/stores/not-a-hash/export.json").status_code == 404
    assert client.get(f"/api/explorer/{task_id}/stores/{'0' * 64}/export.json").status_code == 404


def test_export_supports_daily_archive_task_id(tmp_path: Path) -> None:
    client, _, reports_root = _make_client(tmp_path)
    batch_id = "2026-12-21_09-29-21"
    run_name = "agent_memory__baseline_top50"
    store_hash = "e" * 64
    batch_dir = reports_root / batch_id
    run_dir = batch_dir / run_name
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
                }
            ]
        },
    )
    _write(
        run_dir / "artifacts" / "canonical" / "history-builds" / f"{store_hash}.json",
        {
            "history_id": "conv-daily",
            "source_id": "locomo",
            "sample_id": 1,
            "allocation": _ALLOC,
            "key2ids": {"D1:1": ["u-d1"]},
            "persisted_units": [{"id": "u-d1", "scope": _SCOPE, "layers": {"l0": "daily unit"}}],
        },
    )
    _write(run_dir / "daily_eval_report.json", {"schema_version": 1, "query_diagnostics": []})

    cat = client.get("/api/explorer").raise_for_status().json()
    daily_id = cat["tasks"][0]["id"]
    res = client.get(f"/api/explorer/{daily_id}/export.json")
    assert res.status_code == 200
    payload = res.json()
    assert payload["task"]["daily_batch_id"] == batch_id
    assert payload["summary"]["sample_count"] == 1
    assert payload["samples"][0]["history_id"] == "conv-daily"


def test_export_rejects_corrupt_large_sample_and_mismatched_run_id(tmp_path: Path) -> None:
    client, tasks_root, _ = _make_client(tmp_path)
    task_id, valid_store = _seed_console_task(tasks_root, with_raw_history=True)
    bdir = tasks_root / task_id / "run" / "artifacts" / "canonical" / "history-builds"

    # 1. Corrupt >128 KiB build file with valid fast-prefix header but truncated tail
    corrupt_store = "1" * 64
    prefix = json.dumps(
        {
            "schema_version": 1,
            "history_id": "conv-corrupt",
            "source_id": "locomo",
            "sample_id": 2,
            "persisted_unit_count": 1,
            "allocation": _ALLOC,
        }
    )
    corrupt_body = prefix[:-1] + ',"key2ids":{"D1:1":["u-1"]},"pad":"' + ("x" * 140_000)
    (bdir / f"{corrupt_store}.json").write_text(corrupt_body, encoding="utf-8")

    # 2. Build file with mismatched run_id must be rejected/skipped fail-closed
    wrong_run_store = "2" * 64
    wrong_alloc = {**_ALLOC, "run_id": "other-run-id"}
    _write(
        bdir / f"{wrong_run_store}.json",
        {
            "history_id": "conv-other",
            "source_id": "locomo",
            "sample_id": 3,
            "allocation": wrong_alloc,
            "persisted_units": [{"id": "u-x", "scope": _SCOPE}],
        },
    )

    assert (
        client.get(f"/api/explorer/{task_id}/stores/{corrupt_store}/export.json").status_code == 404
    )
    assert (
        client.get(f"/api/explorer/{task_id}/stores/{wrong_run_store}/export.json").status_code
        == 404
    )

    # Full-task export still produces valid JSON containing only the valid sample
    t_res = client.get(f"/api/explorer/{task_id}/export.json")
    assert t_res.status_code == 200
    tdoc = t_res.json()
    assert [s["store_id"] for s in tdoc["samples"]] == [valid_store]
