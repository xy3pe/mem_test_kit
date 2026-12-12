"""Unit tests for ops_service, environment_service, and sampling_service."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import (
    environment_service,
    ops_service,
    sampling_service,
)


def test_alert_policy_defaults_validation_and_persistence(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    default_pol = ops_service.get_alert_policy(root)
    assert default_pol["enabled"] is False
    assert ops_service.alert_env_overrides(root) == {}

    with pytest.raises(ValueError, match="webhook_url"):
        ops_service.save_alert_policy(root, {"enabled": True, "webhook_url": ""})

    with pytest.raises(ValueError, match="HTTP"):
        ops_service.save_alert_policy(
            root,
            {"enabled": True, "webhook_url": "ftp://hooks.example.invalid/hook"},
        )

    saved = ops_service.save_alert_policy(
        root,
        {
            "enabled": True,
            "webhook_url": "https://hooks.example.invalid/notify",
            "max_score_drop_pct": 2.5,
            "max_retrieval_p95_increase_pct": 30.0,
            "notify_on_judge_change": False,
        },
    )
    assert saved["enabled"] is True
    assert ops_service.get_alert_policy(root) == saved
    env = ops_service.alert_env_overrides(root)
    assert env["DAILY_NOTIFY_WEBHOOK_URL"] == "https://hooks.example.invalid/notify"
    assert env["DAILY_NOTIFY_ON_JUDGE_CHANGE"] == "false"


def test_run_maintenance_prune_validation_and_conflict(tmp_path: Path) -> None:
    calls: list[dict] = []

    def fake_prune(root: Path, **kwargs: object) -> dict:
        calls.append({"root": root, **kwargs})
        return {"mode": "dry-run", "cutoff_date": "2026-01-01", "expired_dates": [], "totals": {}}

    res = ops_service.run_maintenance_prune(
        tmp_path,
        prune_fn=fake_prune,
        keep_days=14,
        apply=False,
        skip_backend=True,
    )
    assert res["mode"] == "dry-run"
    assert calls[0]["keep_days"] == 14

    with pytest.raises(ValueError, match="keep_days"):
        ops_service.run_maintenance_prune(tmp_path, prune_fn=fake_prune, keep_days=0)

    def busy_prune(root: Path, **kwargs: object) -> dict:
        del kwargs
        if str(root):
            raise SystemExit("清理锁冲突")
        return {}

    with pytest.raises(ConflictError, match="清理锁冲突"):
        ops_service.run_maintenance_prune(tmp_path, prune_fn=busy_prune)


def test_disk_readiness_and_environment_inventory(tmp_path: Path) -> None:
    disk = ops_service.check_disk_readiness(tmp_path, min_free_gb=0.0001)
    assert disk["ok"] is True
    assert disk["free_gb"] > 0

    inv = environment_service.inventory(tmp_path)
    assert "machines" in inv
    assert "python_envs" in inv
    assert "backends" in inv

    default_env = environment_service.default_environment("agent_memory", tmp_path)
    assert environment_service.validate_environment(default_env, "agent_memory") == default_env
    with pytest.raises(ValueError, match="不支持"):
        environment_service.validate_environment(
            {**default_env, "backend_image": "sqlite"},
            "agent_memory",
        )


def test_cache_storage_counts_wal_and_shm(tmp_path: Path) -> None:
    cdir = tmp_path / "cache"
    cdir.mkdir()
    (cdir / "llm-responses.sqlite3").write_bytes(b"a" * 100)
    (cdir / "llm-responses.sqlite3-wal").write_bytes(b"b" * 25)
    usage = environment_service.cache_storage([cdir])
    assert usage["llm"] == {"bytes": 125, "databases": 1}
    assert usage["embedding"] == {"bytes": 0, "databases": 0}


def test_sampling_presets_targeted_preview_and_eval_sets(tmp_path: Path) -> None:
    presets = sampling_service.catalog()
    assert presets["extended"]["count"] == 1152
    assert presets["full"]["count"] == 1174
    assert presets["locomo_refined_full"]["count"] == 1382
    assert sampling_service.validate_sample("locomo_refined_full") == "locomo_refined_full"
    assert "one" in presets
    assert "mini" in presets
    assert presets["one"]["count"] >= 1
    assert sampling_service.validate_sample("mini") == "mini"

    bench = tmp_path / "bench"
    ds_dir = bench / "datasets" / "daily-v1"
    ds_dir.mkdir(parents=True)
    rows = [
        {
            "source_id": "locomo",
            "query": {
                "query_id": "q1",
                "history_id": "h1",
                "question": "What?",
                "canonical_family": "factual",
            },
        },
        {
            "source_id": "locomo",
            "query": {
                "query_id": "q2",
                "history_id": "h1",
                "question": "When?",
                "canonical_family": "temporal",
            },
        },
    ]
    (ds_dir / "daily-v1-query-details.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    qcat = sampling_service.targeted_question_catalog(tmp_path, bench=bench)
    assert qcat["catalog_available"] is True
    assert len(qcat["questions"]) == 2

    preview = sampling_service.preview_targeted_queries(
        tmp_path, ["q1", "q2", "missing_q"], bench=bench
    )
    assert preview["query_count"] == 2
    assert preview["history_count"] == 1
    assert preview["missing_ids"] == ["missing_q"]

    saved = sampling_service.save_eval_set(
        tmp_path, ["q1", "q2", "q1"], label="Smoke Subset", source_run="2026-01-01/run"
    )
    assert saved["query_ids"] == ["q1", "q2"]
    loaded = sampling_service.get_eval_set(tmp_path, saved["id"])
    assert loaded["label"] == "Smoke Subset"

    with pytest.raises(ValueError, match="无效的定向题单 ID"):
        sampling_service.get_eval_set(tmp_path, "../escape")
