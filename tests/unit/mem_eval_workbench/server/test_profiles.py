"""Unit tests for ModelProfile, SystemProfile, diffing, 1D sweep, and 4D launch assembly."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mem_eval_workbench.server.config import DEFAULT_LLM_ENDPOINT
from mem_eval_workbench.server.services import model_profiles as mp
from mem_eval_workbench.server.services import native_profiles as native
from mem_eval_workbench.server.services import system_profiles as sp


def _sample_model_payload(name: str = "Test Model") -> dict:
    role = {
        "model": "DeepSeek-V4.1-Flash-1017",
        "base_url": DEFAULT_LLM_ENDPOINT,
        "api_key_env": "API_KEY",
        "max_tokens": 4096,
        "temperature": 0.0,
        "thinking_enabled": False,
        "reasoning_effort": "",
        "rpm": 45.0,
    }
    return {
        "name": name,
        "description": "unit test profile",
        "roles": {
            "memory_llm": dict(role),
            "qa_llm": dict(role),
            "judge_llm": {**role, "model": "Judge-Model", "api_key_env": "JUDGE_API_KEY"},
            "embedding": {
                "model": "bge-m3:567m",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key_env": "EMBED_API_KEY",
                "dimensions": 1024,
                "send_dimensions": False,
            },
            "reranker": {"enabled": False},
        },
    }


def _sample_system_payload(name: str = "Baseline Top20", cutoff: int = 20) -> dict:
    return {
        "name": name,
        "description": "agent memory test profile",
        "subject_id": "agent_memory",
        "cutoff": cutoff,
        "cutoffs": [cutoff],
        "daily_routine": False,
        "method": {
            "base_preset": "baseline_top50",
            "engine": "in_memory",
            "access_mode": "sdk",
            "feature_packs": [],
            "overrides": {},
        },
    }


def test_model_profile_crud_and_default_seeding(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    listed = mp.list_model_profiles(root, kit=tmp_path)
    assert len(listed) == 1
    assert listed[0]["id"] == "default"
    assert "113.46" not in listed[0]["roles"]["memory_llm"]["base_url"]

    saved = mp.save_model_profile(
        root,
        _sample_model_payload("Custom LLM"),
        mp.ModelProfileSaveOptions(profile_id="custom-1", created_by="alice"),
    )
    assert saved["id"] == "custom-1"
    assert saved["created_by"] == "alice"

    fetched = mp.get_model_profile(root, "custom-1")
    assert fetched["name"] == "Custom LLM"

    with pytest.raises(ValueError, match="内置默认模型预设不可删除"):
        mp.delete_model_profile(root, "default")

    deleted = mp.delete_model_profile(root, "custom-1")
    assert deleted == {"deleted": True, "id": "custom-1"}
    with pytest.raises(mp.ModelProfileNotFound):
        mp.get_model_profile(root, "custom-1")


def test_model_profile_fingerprints_decouple_transport_from_semantics() -> None:
    base = mp.validate_model_profile(_sample_model_payload("A"), profile_id="a")
    moved_payload = _sample_model_payload("B")
    moved_payload["roles"]["memory_llm"]["base_url"] = "https://mirror.example.invalid/v1"
    moved_payload["roles"]["memory_llm"]["rpm"] = 99.0
    moved = mp.validate_model_profile(moved_payload, profile_id="b")

    assert base["sut_model_fingerprint"] == moved["sut_model_fingerprint"]
    assert base["judge_model_fingerprint"] == moved["judge_model_fingerprint"]
    assert base["transport_fingerprint"] != moved["transport_fingerprint"]

    judge_changed = _sample_model_payload("C")
    judge_changed["roles"]["judge_llm"]["model"] = "Different-Judge"
    c_prof = mp.validate_model_profile(judge_changed, profile_id="c")
    assert base["sut_model_fingerprint"] == c_prof["sut_model_fingerprint"]
    assert base["judge_model_fingerprint"] != c_prof["judge_model_fingerprint"]


def test_model_profile_credential_resolution() -> None:
    prof = mp.validate_model_profile(_sample_model_payload("Creds"), profile_id="creds")
    creds = mp.resolve_model_profile_credentials(
        prof,
        fallback_credential="fallback-tok",
        service_keys={"judge_api_key": "explicit-judge"},
        env={"API_KEY": "env-main"},
    )
    assert creds["api_key"] == "env-main"
    assert creds["qa_api_key"] == "env-main"
    assert creds["judge_api_key"] == "explicit-judge"
    assert creds["embedding_api_key"] == "ollama"


def test_system_profile_crud_versioning_and_diff(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    p1 = sp.save_system_profile(
        root,
        _sample_system_payload("Scheme A", cutoff=20),
        sp.SystemProfileSaveOptions(profile_id="scheme-a", created_by="bob"),
    )
    assert p1["revision"] == 1
    assert p1["native_config_sha256"]

    p1_v2 = sp.save_system_profile(
        root,
        _sample_system_payload("Scheme A v2", cutoff=30),
        sp.SystemProfileSaveOptions(profile_id="scheme-a", created_by="bob"),
    )
    assert p1_v2["revision"] == 2
    assert len(p1_v2["history"]) == 1
    assert p1_v2["config_fingerprint"] != p1["config_fingerprint"]

    p2 = sp.save_system_profile(
        root,
        _sample_system_payload("Scheme B", cutoff=50),
        sp.SystemProfileSaveOptions(profile_id="scheme-b"),
    )
    diff = sp.diff_system_profiles(root, "scheme-a", "scheme-b")
    assert diff["a"]["id"] == "scheme-a"
    assert diff["b"]["id"] == "scheme-b"
    assert diff["same_fingerprint"] is False
    assert p2["id"] == "scheme-b"

    deleted = sp.delete_system_profile(root, "scheme-b")
    assert deleted == {"deleted": True, "id": "scheme-b"}


def test_system_profile_rejects_forbidden_deployment_keys() -> None:
    bad = _sample_system_payload("Bad")
    bad["method"]["endpoint"] = DEFAULT_LLM_ENDPOINT
    with pytest.raises(ValueError, match="禁止包含部署或运行参数"):
        sp.validate_system_profile(bad)


def test_system_profile_1d_sweep_and_4d_assembly(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    base = sp.save_system_profile(
        root,
        _sample_system_payload("Sweep Base", cutoff=10),
        sp.SystemProfileSaveOptions(profile_id="sweep-base"),
    )
    variants = sp.preview_1d_sweep(base, "cutoff", [10, 20, 20])
    assert len(variants) == 3
    assert variants[0]["duplicate"] is False
    assert variants[1]["duplicate"] is False
    assert variants[2]["duplicate"] is True

    with pytest.raises(ValueError, match="禁止扫描非方法参数"):
        sp.preview_1d_sweep(base, "endpoint", ["a", "b"])

    model_prof = mp.validate_model_profile(_sample_model_payload("M"), profile_id="m")
    assembled = sp.assemble_task_config(
        base,
        model_prof,
        "mini",
        sp.TaskAssemblyOptions(runtime={"workers": 4, "backend_mode": "external"}),
    )
    assert assembled["subject_id"] == "agent_memory"
    assert assembled["workers"] == 4
    assert assembled["cutoff"] == 10
    assert assembled["endpoint"] == DEFAULT_LLM_ENDPOINT
    meta = sp.profile_metadata_for_target(base, model_prof)
    assert meta["system_profile_id"] == "sweep-base"
    assert meta["model_profile_id"] == "m"


def test_load_profile_hydrates_method_from_per_profile_native_sha256_yaml(tmp_path: Path) -> None:
    sdir = tmp_path / "system-profiles"
    sdir.mkdir(parents=True)

    am_doc = native.from_method({"engine": "in_memory", "infer": True, "classifier": "llm"})
    am_sha = native.store(sdir / "agent_memory__baseline_top50", am_doc)
    (sdir / "agent_memory__baseline_top50.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "agent_memory__baseline_top50",
                "name": "Agent Memory · baseline_top50",
                "subject_id": "agent_memory",
                "cutoff": 50,
                "cutoffs": [50],
                "daily_routine": True,
                "native_sha256": am_sha,
                "access_mode": "sdk",
                "created": "2026-12-05T02:13:24+00:00",
                "updated": "2026-12-05T07:29:32+00:00",
            }
        ),
        encoding="utf-8",
    )

    comp_doc = {"batch_size": 32, "chunk_overlap": 200, "chunk_size": 1200}
    comp_sha = native.store(sdir / "mnemotree__default_top50", comp_doc)
    (sdir / "mnemotree__default_top50.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "mnemotree__default_top50",
                "name": "mnemotree · mnemotree_default_top50",
                "subject_id": "mnemotree",
                "cutoff": 50,
                "cutoffs": [50],
                "daily_routine": True,
                "native_sha256": comp_sha,
            }
        ),
        encoding="utf-8",
    )

    loaded_am = sp.get_system_profile(tmp_path, "agent_memory__baseline_top50")
    assert loaded_am["method"]["engine"] == "in_memory"
    assert loaded_am["native_config"] == am_doc
    assert loaded_am["native_config_sha256"] == am_sha
    assert loaded_am["source_method"] == loaded_am["method"]

    model_prof = mp.validate_model_profile(_sample_model_payload("M"), profile_id="m")
    assembled_am = sp.assemble_task_config(loaded_am, model_prof, "mini")
    assert assembled_am["subject_id"] == "agent_memory"
    assert assembled_am["cutoff"] == 50

    loaded_comp = sp.get_system_profile(tmp_path, "mnemotree__default_top50")
    assert loaded_comp["method"] == {"system_params": comp_doc}
    assembled_comp = sp.assemble_task_config(loaded_comp, model_prof, "mini")
    assert assembled_comp["system_params"] == comp_doc
