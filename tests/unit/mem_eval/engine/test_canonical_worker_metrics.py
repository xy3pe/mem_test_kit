"""Unit tests for canonical worker metrics flush, query index, ES refresh, and Milvus reads."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import yaml

from mem_eval.engine.launcher.manifest import history_build_path, history_query_index_path
from mem_eval.engine.method_profile import sdk
from mem_eval.engine.workers.canonical_worker import (
    RUNNING_METRICS_FLUSH_SECONDS,
    RUNNING_METRICS_FLUSH_TURNS,
    build_query_index_payload,
    collect_query_usage,
    load_memory_config,
    load_query_build_payload,
    provenance_index,
    query_read_config_payload,
    refresh_elasticsearch_indexes,
    should_flush_running_metrics,
    with_strong_milvus_config,
    write_json,
)
from mem_eval.metrics.failure_diagnosis import extract_history_build_index

REPO_ROOT = Path(__file__).resolve().parents[4]


class _FakeJiuwenConfig:
    """Offline stand-in for ``jiuwen_memory.config.config.Config``."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = deepcopy(payload)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> _FakeJiuwenConfig:
        return cls(payload)

    def context(self) -> SimpleNamespace:
        namespaces: dict[str, dict[str, SimpleNamespace]] = {}
        for namespace, instances in self._payload.items():
            if namespace == "globals" or not isinstance(instances, dict):
                continue
            namespaces[namespace] = {
                name: SimpleNamespace(
                    target=spec.get("target") if isinstance(spec, dict) else spec,
                    params=dict(spec.get("params", {})) if isinstance(spec, dict) else {},
                )
                for name, spec in instances.items()
            }
        return SimpleNamespace(
            globals=dict(self._payload.get("globals", {})),
            namespaces=namespaces,
        )


def _fake_jiuwen_modules() -> dict[str, types.ModuleType]:
    jm_pkg = types.ModuleType("jiuwen_memory")
    jm_cfg_pkg = types.ModuleType("jiuwen_memory.config")
    jm_cfg_mod = types.ModuleType("jiuwen_memory.config.config")
    jm_cfg_mod.Config = _FakeJiuwenConfig  # type: ignore[attr-defined]
    jm_entry_pkg = types.ModuleType("jiuwen_memory_entry")
    jm_entry_core = types.ModuleType("jiuwen_memory_entry.core")
    jm_entry_loader = types.ModuleType("jiuwen_memory_entry.core.config_loader")

    def _load_layer(path: str) -> Any:
        return yaml.safe_load(Path(path).read_text(encoding="utf-8"))

    jm_entry_loader.load_layer = _load_layer  # type: ignore[attr-defined]
    return {
        "jiuwen_memory": jm_pkg,
        "jiuwen_memory.config": jm_cfg_pkg,
        "jiuwen_memory.config.config": jm_cfg_mod,
        "jiuwen_memory_entry": jm_entry_pkg,
        "jiuwen_memory_entry.core": jm_entry_core,
        "jiuwen_memory_entry.core.config_loader": jm_entry_loader,
    }


class WorkerMetricsFlushTests(unittest.TestCase):
    def test_write_json_respects_fsync_and_already_snapshotted_flags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "add_metrics.json"
            with patch.object(os, "fsync", wraps=os.fsync) as fsync_spy:
                write_json(path, {"status": "running", "turns": [1]}, fsync=False, indent=None)
                self.assertEqual(fsync_spy.call_count, 0)
                self.assertEqual(
                    json.loads(path.read_text(encoding="utf-8"))["status"],
                    "running",
                )

                write_json(path, {"status": "completed", "turns": [1]}, fsync=True)
                self.assertEqual(fsync_spy.call_count, 1)
                self.assertEqual(
                    json.loads(path.read_text(encoding="utf-8"))["status"],
                    "completed",
                )

            with patch("mem_eval.engine.workers.canonical_io.snapshot_value") as snap_mock:
                write_json(path, {"ok": True}, fsync=False, indent=None, already_snapshotted=True)
                snap_mock.assert_not_called()

    def test_running_metrics_throttle_policy(self) -> None:
        self.assertTrue(should_flush_running_metrics(1, 0.0, 0.1))
        self.assertFalse(should_flush_running_metrics(2, 0.1, 0.2))
        self.assertFalse(should_flush_running_metrics(RUNNING_METRICS_FLUSH_TURNS - 1, 0.1, 1.0))
        self.assertTrue(should_flush_running_metrics(RUNNING_METRICS_FLUSH_TURNS, 0.1, 1.0))
        self.assertTrue(should_flush_running_metrics(2, 0.1, 0.1 + RUNNING_METRICS_FLUSH_SECONDS))

    def test_query_index_matches_full_history_build_and_avoids_reading_observer_blob(self) -> None:
        persisted = [
            {
                "id": "u1",
                "segments": [{"content": "First fact about Tokyo"}],
                "temporal": {"t_message": "2023-10-15T20:50:05+00:00"},
                "system_metadata": {"session_id": "s1", "turn_id": "t1", "speaker": "user"},
            },
            {
                "id": "u2",
                "provenance": ["u1"],
                "segments": [{"content": "Merged summary " + ("x" * 450)}],
                "temporal": {
                    "t_event": "2023-10-14T00:00:00",
                    "t_message": "2023-10-15T20:50:10+00:00",
                },
                "system_metadata": {"session_id": "s1", "turn_id": "t2"},
            },
        ]
        key2ids = {"e1": ["u1"]}
        key_sessions = {"e1": ["s1"]}
        full_build = {
            "history_id": "h1",
            "key2ids": key2ids,
            "key_sessions": key_sessions,
            "persisted_units": persisted,
            "observer": {"huge": ["trace"] * 50},
        }
        qidx = build_query_index_payload(
            "h1",
            key_sessions=key_sessions,
            key2ids=key2ids,
            persisted_payloads=persisted,
        )
        self.assertEqual(provenance_index(qidx), provenance_index(full_build))
        self.assertEqual(
            qidx["units_by_id"],
            extract_history_build_index(full_build)["units_by_id"],
        )
        self.assertNotIn("observer", qidx)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_json(root / history_query_index_path("h1"), qidx, fsync=False, indent=None)
            loaded = load_query_build_payload(root, "h1", allow_index=True)
            self.assertEqual(loaded["provenance_index"], {"u1": ["e1"], "u2": ["e1"]})

            write_json(root / history_build_path("h2"), full_build, fsync=False, indent=None)
            loaded_full = load_query_build_payload(root, "h2", allow_index=True)
            self.assertEqual(loaded_full["history_id"], "h1")
            self.assertIn("observer", loaded_full)

    def test_console_sdk_profile_defaults_align_with_eval_storage_settings(self) -> None:
        self.assertIsInstance(sdk.EXAMPLE["fulltext_store"]["default"]["params"]["refresh"], str)
        self.assertEqual(sdk.EXAMPLE["fulltext_store"]["default"]["params"]["refresh"], "false")
        self.assertEqual(
            sdk.EXAMPLE["fulltext_store"]["schema_entities"]["params"]["refresh"],
            "false",
        )
        self.assertEqual(sdk.EXAMPLE["vector_store"]["default"]["params"]["metric_type"], "IP")
        self.assertEqual(
            sdk.EXAMPLE["vector_store"]["schema_entities"]["params"]["metric_type"],
            "IP",
        )
        self.assertEqual(
            sdk.EXAMPLE["vector_store"]["default"]["params"]["consistency_level"],
            "Session",
        )
        self.assertEqual(
            sdk.EXAMPLE["vector_store"]["schema_entities"]["params"]["consistency_level"],
            "Session",
        )
        entity_params = sdk.EXAMPLE["entity_store"]["default"]["params"]
        self.assertEqual(entity_params["number_of_shards"], 1)
        self.assertEqual(entity_params["number_of_replicas"], 0)
        self.assertEqual(entity_params["refresh_interval"], "100ms")
        catalog = sdk.catalog()
        self.assertIn("yaml", catalog)
        self.assertIn("refresh: 'false'", catalog["yaml"])
        self.assertIn("metric_type: IP", catalog["yaml"])
        self.assertIn("consistency_level: Session", catalog["yaml"])
        self.assertIn("number_of_replicas: 0", catalog["yaml"])
        self.assertIn("refresh_interval: 100ms", catalog["yaml"])

        sdk.validate(deepcopy(sdk.EXAMPLE))
        for ok_interval in ("50ms", " 250MS ", "1s", "9s", ""):
            candidate = deepcopy(sdk.EXAMPLE)
            candidate["entity_store"]["default"]["params"]["refresh_interval"] = ok_interval
            sdk.validate(candidate)
        legacy = deepcopy(sdk.EXAMPLE)
        legacy["entity_store"]["default"]["params"].pop("number_of_replicas")
        legacy["entity_store"]["default"]["params"].pop("refresh_interval")
        sdk.validate(legacy)
        for bad_interval in ("-1", "0ms", "1.5s", "1\uff10ms", "10s", "1m", "abc", 100, True):
            broken = deepcopy(sdk.EXAMPLE)
            broken["entity_store"]["default"]["params"]["refresh_interval"] = bad_interval
            with self.subTest(bad_interval=bad_interval), self.assertRaises(ValueError):
                sdk.validate(broken)
        bad_replicas = deepcopy(sdk.EXAMPLE)
        bad_replicas["entity_store"]["default"]["params"]["number_of_replicas"] = -1
        with self.assertRaises(ValueError):
            sdk.validate(bad_replicas)

        daily_base = yaml.safe_load(
            (REPO_ROOT / "configs/suites/longmemeval_0804.yml").read_text(encoding="utf-8")
        )
        for slot in ("default", "layers_l0", "layers_l1"):
            self.assertEqual(
                daily_base["memory_api"]["vector_store"][slot]["params"]["consistency_level"],
                "Session",
            )

    def test_refresh_elasticsearch_indexes_flushes_existing_and_skips_missing(self) -> None:
        class _NotFound(Exception):
            status_code = 404

        class _Boom(Exception):
            status_code = 500

        class _FakeIndices:
            def __init__(
                self,
                existing: set[str],
                *,
                fail_on: dict[str, Exception] | None = None,
            ) -> None:
                self.existing = existing
                self.fail_on = fail_on or {}
                self.refreshed: list[str] = []

            def exists(self, *, index: str) -> bool:
                return index in self.existing

            def refresh(self, *, index: str) -> None:
                if index in self.fail_on:
                    raise self.fail_on[index]
                self.refreshed.append(index)

        class _FakeClient:
            def __init__(self, indices: _FakeIndices) -> None:
                self.indices = indices

        client = _FakeClient(
            _FakeIndices(
                {"idx_default", "idx_l1", "idx_race_404"},
                fail_on={"idx_race_404": _NotFound("missing")},
            )
        )
        done = refresh_elasticsearch_indexes(
            client, ("idx_l0", "idx_l1", "idx_default", "idx_race_404", "")
        )
        self.assertEqual(done, ["idx_l1", "idx_default"])
        self.assertEqual(client.indices.refreshed, ["idx_l1", "idx_default"])

        failing = _FakeClient(_FakeIndices({"idx_default"}, fail_on={"idx_default": _Boom("500")}))
        with self.assertRaises(_Boom):
            refresh_elasticsearch_indexes(failing, ("idx_default",))

    def test_query_read_config_upgrades_milvus_to_strong_without_mutating_source(self) -> None:
        raw = {
            "globals": {"add_infer": True, "vector_enabled": True},
            "vector_store": {
                "default": {
                    "target": "milvus",
                    "params": {"uri": "http://127.0.0.1:19530", "consistency_level": "Session"},
                },
                "schema_entities": {
                    "target": "milvus",
                    "params": {"uri": "http://127.0.0.1:19530"},
                },
                "pg": {"target": "pgvector", "params": {"dsn": "postgresql://localhost/db"}},
                "sharded": {
                    "target": "shard_routed",
                    "params": {
                        "inner": {"target": "milvus", "params": {"consistency_level": "Session"}},
                        "shards": {
                            "s1": {"target": "milvus", "params": {"consistency_level": "Bounded"}},
                        },
                    },
                },
            },
        }
        snapshot_before = deepcopy(raw)
        upgraded = query_read_config_payload(raw)
        self.assertEqual(raw, snapshot_before)
        self.assertNotIn("add_infer", upgraded["globals"])
        self.assertEqual(
            upgraded["vector_store"]["default"]["params"]["consistency_level"], "Strong"
        )
        self.assertEqual(
            upgraded["vector_store"]["schema_entities"]["params"]["consistency_level"],
            "Strong",
        )
        self.assertNotIn("consistency_level", upgraded["vector_store"]["pg"]["params"])
        self.assertEqual(
            upgraded["vector_store"]["sharded"]["params"]["inner"]["params"]["consistency_level"],
            "Strong",
        )
        self.assertEqual(
            upgraded["vector_store"]["sharded"]["params"]["shards"]["s1"]["params"][
                "consistency_level"
            ],
            "Strong",
        )

        with tempfile.TemporaryDirectory() as directory:
            cfg_path = Path(directory) / "memory.json"
            cfg_path.write_text(json.dumps({"memory_api": raw}), encoding="utf-8")
            with patch.dict(sys.modules, _fake_jiuwen_modules()):
                build_cfg, payload = load_memory_config(cfg_path)
                query_cfg = with_strong_milvus_config(build_cfg, payload)
                self.assertEqual(
                    payload["vector_store"]["default"]["params"]["consistency_level"],
                    "Session",
                )
                self.assertEqual(
                    build_cfg.context()
                    .namespaces["vector_store"]["default"]
                    .params["consistency_level"],
                    "Session",
                )
                self.assertEqual(
                    query_cfg.context()
                    .namespaces["vector_store"]["default"]
                    .params["consistency_level"],
                    "Strong",
                )
                self.assertEqual(
                    query_cfg.context()
                    .namespaces["vector_store"]["schema_entities"]
                    .params["consistency_level"],
                    "Strong",
                )
                sentinel = object()
                self.assertIs(with_strong_milvus_config(sentinel, payload), sentinel)

    def test_collect_query_usage_splits_upstream_and_wall_latencies(self) -> None:
        rows = (
            {
                "event": "model_call_attempt",
                "query_id": "q1",
                "stage": "answer",
                "status": "success",
                "cache_status": "hit",
                "elapsed_ms": 1.5,
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            },
            {
                "event": "model_call_attempt",
                "query_id": "q1",
                "stage": "judge",
                "status": "success",
                "cache_status": "miss",
                "elapsed_ms": 240.0,
                "usage": {"prompt_tokens": 30, "completion_tokens": 4},
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            audit_path = Path(directory) / "api_audit.jsonl"
            audit_path.write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n",
                encoding="utf-8",
            )
            usage = collect_query_usage(audit_path, "q1")
            self.assertAlmostEqual(usage["latency_ms_sum"], 241.5)
            self.assertAlmostEqual(usage["upstream_latency_ms_sum"], 240.0)
            self.assertEqual(usage["upstream_latency_count"], 1)
            self.assertEqual(usage["by_stage"]["answer"]["upstream_latency_count"], 0)
            self.assertAlmostEqual(usage["by_stage"]["answer"]["upstream_latency_ms_sum"], 0.0)
            self.assertEqual(usage["by_stage"]["judge"]["upstream_latency_count"], 1)
            self.assertAlmostEqual(usage["by_stage"]["judge"]["upstream_latency_ms_sum"], 240.0)


if __name__ == "__main__":
    unittest.main()
