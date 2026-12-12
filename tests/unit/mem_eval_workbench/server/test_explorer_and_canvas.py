"""Unit tests for Explorer, overrides, SDK bindings, canvas, and native profiles."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mem_eval_workbench.server.services import (
    canvas_service,
    explorer_queries,
    explorer_service,
    memory_overrides,
    native_profiles,
    sdk_profile_service,
    system_profiles,
)


def _setup_explorer_task(root: Path, task_id: str, store_hash: str) -> Path:
    folder = root / task_id
    run_dir = folder / "run"
    bdir = run_dir / "artifacts" / "canonical" / "history-builds"
    bdir.mkdir(parents=True)
    scope = {"org": "local", "space": "default", "user": "u1", "agent": "", "session": ""}
    task_doc = {
        "id": task_id,
        "created": "2026-04-12T00:00:00+00:00",
        "status": "succeeded",
        "daily_batch_id": "2026-04-12",
        "daily_target_id": "agent_memory__baseline_top50",
        "config": {"name": "Explorer Task", "subject_id": "agent_memory", "cutoff": 10},
    }
    (folder / "task.json").write_text(json.dumps(task_doc), encoding="utf-8")
    (folder / "execution.log").write_text("line1\n中文日志行\nline3\n", encoding="utf-8")
    (run_dir / "mini8-run.json").write_text(json.dumps({"run_id": "run-123"}), encoding="utf-8")
    alloc = {
        "schema_version": 1,
        "memory_store_id": "1" * 64,
        "run_id": "run-123",
        "sample_id": 0,
        "sample_attempt": 1,
        "purpose": "formal_eval",
        "method_fingerprint": "f" * 64,
        "created_at": "2026-04-12T00:00:00+00:00",
        "scope": scope,
        "redis": {
            "url_identity": "redis://127.0.0.1:6399/0",
            "database": 0,
            "scope_prefix": "local:default:u1:_:_:",
        },
        "elasticsearch": {
            "endpoint_identity": "http://127.0.0.1:9299",
            "indexes": ["idx_l0", "idx_l1", "idx_l2"],
        },
        "milvus": {
            "uri_identity": "http://127.0.0.1:19599",
            "collections": ["col_l0", "col_l1", "col_l2"],
        },
    }
    build_doc = {
        "history_id": "hist-1",
        "source_id": "locomo",
        "memory_store_allocation": alloc,
        "persisted_units": [
            {"id": "u-1", "scope": scope, "tier": "episodic", "content": "Alice likes coffee"},
            {"id": "u-2", "scope": scope, "tier": "semantic", "content": "Bob plays chess"},
        ],
    }
    (bdir / f"{store_hash}.json").write_text(json.dumps(build_doc), encoding="utf-8")
    report = {
        "3_question_results_and_accuracy": {
            "questions": [
                {
                    "query_id": "q-1",
                    "history_id": "hist-1",
                    "passed": False,
                    "recalled_unit_ids": ["u-1"],
                }
            ]
        }
    }
    (run_dir / "daily_eval_report.json").write_text(json.dumps(report), encoding="utf-8")
    return folder


def test_explorer_catalog_stores_questions_records_and_logs(tmp_path: Path) -> None:
    tid = "a" * 32
    shash = "b" * 64
    folder = _setup_explorer_task(tmp_path, tid, shash)

    cat = explorer_service.task_catalog(tmp_path)
    assert len(cat) == 1
    assert cat[0]["id"] == tid
    assert (
        explorer_service.resolve_report_task(
            tmp_path, date="2026-04-12", run_name="agent_memory__baseline_top50"
        )
        == tid
    )

    stores = explorer_service.store_catalog(folder)
    assert stores["has_logs"] is True
    assert len(stores["stores"]) == 1
    assert stores["stores"][0]["unit_count"] == 2
    assert stores["stores"][0]["failed_count"] == 1

    qs = explorer_service.task_questions_catalog(folder)
    assert qs["total"] == 1
    assert qs["has_report"] is True
    assert qs["items"][0]["store_id"] == shash
    assert qs["items"][0]["has_snapshot"] is True
    assert qs["questions"][0]["store_id"] == shash
    assert len(qs["stores"]) == 1
    assert qs["stores"][0]["id"] == shash
    assert qs["stores"][0]["name"] == "hist-1"
    assert len(qs["datasets"]) == 1

    scope = stores["stores"][0]["scope"]
    listed = explorer_service.task_read(
        folder, shash, "list", {"scope": scope, "tier": "episodic", "query": "coffee"}
    )
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == "u-1"
    assert listed["tier_counts"]["episodic"] == 1
    assert listed["tier_counts"]["semantic"] == 1

    unit = explorer_service.task_read(folder, shash, "get", {"scope": scope, "unit_id": "u-2"})
    assert unit["content"] == "Bob plays chess"

    q_resp = explorer_service.task_read(folder, shash, "questions", {"scope": scope})
    assert q_resp["count"] == 1
    assert q_resp["failed_count"] == 1
    assert q_resp["snapshot_unit_count"] == 2
    assert q_resp["items"][0]["present_unit_ids"] == ["u-1"]

    log_data = explorer_queries.log_page(folder, {})
    assert "中文日志行" in log_data["text"]
    with pytest.raises(ValueError, match="日志游标无效"):
        explorer_queries.log_page(folder, {"before": "10", "after": "5"})


def test_large_build_index_reads_only_metadata_prefix(tmp_path: Path) -> None:
    from unittest.mock import patch

    from pydantic import TypeAdapter

    store = "d" * 64
    folder = _setup_explorer_task(tmp_path, "b" * 32, store)
    path = explorer_queries.build_dir(folder) / f"{store}.json"
    doc = json.loads(path.read_bytes())
    units = doc.pop("persisted_units")
    doc["allocation"] = doc.pop("memory_store_allocation")
    doc.update(persisted_unit_count=len(units), key2ids={"event": ["x" * 200000]})
    doc["persisted_units"] = units
    path.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    with patch.object(TypeAdapter, "validate_json") as full_read:
        catalog = explorer_service.task_questions_catalog(folder)
        full_read.assert_not_called()
    assert catalog["stores"][0]["unit_count"] == 2
    assert catalog["stores"][0]["scope"]["user"] == "u1"


def test_large_build_counts_only_top_level_units(tmp_path: Path) -> None:
    store = "c" * 64
    folder = _setup_explorer_task(tmp_path, "a" * 32, store)
    path = explorer_queries.build_dir(folder) / f"{store}.json"
    doc = json.loads(path.read_bytes())
    doc["persisted_units"][0]["metadata"] = {"persisted_unit_count": 55}
    doc["persisted_units"][1]["content"] = '中文 ] " } {' * 20000
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    catalog = explorer_service.task_questions_catalog(folder)
    assert catalog["stores"][0]["unit_count"] == 2
    assert catalog["stores"][0]["scope"]["user"] == "u1"


def test_memory_overrides_validation_and_apply() -> None:
    valid = memory_overrides.validate_overrides(
        {
            "fuser.default.target": "BM25_scored_fuser",
            "fuser.default.params.bm25_k1": 1.5,
            "retriever.default.params.rerank_enabled": True,
        }
    )
    assert valid["fuser.default.target"] == "BM25_scored_fuser"

    with pytest.raises(ValueError, match="无法通过 KV 配置"):
        memory_overrides.validate_overrides({"globals.api_key": "secret"})

    with pytest.raises(ValueError, match="语义判定阈值不能高于直接去重阈值"):
        memory_overrides.validate_overrides(
            {
                "evolver.default.params.dedup_medium_similarity": 0.95,
                "evolver.default.params.dedup_high_similarity": 0.8,
            }
        )

    mem_api: dict = {
        "fuser": {"default": {"target": "weighted_rrf", "params": {}}},
        "retriever": {"default": {"params": {}}},
    }
    memory_overrides.apply_overrides(mem_api, {"fuser.default.target": "BM25_scored_fuser"})
    assert mem_api["fuser"]["default"]["params"]["tokenizer"] == "default"


def test_sdk_profile_bindings_and_echo_fail_closed() -> None:
    mem: dict = {
        "llm": {"default": {"target": "evaluation_llm"}},
        "evolver": {"default": {"target": "orchestrating_evaluation", "params": {}}},
        "extractor": {"default": {"target": "llm", "params": {}}},
        "query_parser": {"default": {"params": {"rewrite_enabled": True}}},
    }
    sdk_profile_service.bind_evaluation_stage_llms(mem)
    sdk_profile_service.validate_evaluation_memory_bindings(mem)

    bad_mem = {
        "llm": {"default": {"target": "echo"}},
        "extractor": {"default": {"target": "llm", "params": {"llm": "default"}}},
    }
    with pytest.raises(ValueError, match="echo"):
        sdk_profile_service.validate_evaluation_memory_bindings(bad_mem)


def test_canvas_service_and_native_profiles(tmp_path: Path) -> None:
    sut = tmp_path / "sut"
    sut.mkdir()
    schema = canvas_service.load_sut_schema(sut)
    assert schema["parameter_count"] > 0

    resolved = canvas_service.resolve_canonical_payload(
        sut,
        {"base_preset": "baseline_top50", "cutoff": 20},
        system_profiles.compute_system_config_fingerprint,
    )
    assert "canonical" in resolved
    assert "system_config_fingerprint" in resolved

    doc = native_profiles.from_method(resolved["canonical"])
    assert native_profiles.method_digest(doc)
    with pytest.raises(ValueError, match="环境变量引用"):
        native_profiles.validate({"globals": {"llm_api_key": "raw-secret"}}, "agent_memory")
