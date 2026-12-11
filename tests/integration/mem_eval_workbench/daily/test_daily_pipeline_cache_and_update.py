"""Integration tests for embedding proxy, multi-key pool, daily updater, and backend pruning."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from mem_eval.common.contracts.memory_store import (
    ElasticsearchMemoryLocator,
    MemoryStoreAllocation,
    MilvusMemoryLocator,
    RedisMemoryLocator,
    ScopeIdentity,
)
from mem_eval.engine.lifecycle import MemoryStoreLifecycle
from mem_eval.model_access.common_call import HttpResponse
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval_workbench.daily import response_transport as rt
from mem_eval_workbench.daily.retention import PRUNED_MANIFEST_NAME, prune_reports_root
from mem_eval_workbench.daily.suite_config import DEFAULT_SUITE_CONFIG, load_suite_config
from mem_eval_workbench.daily.updater import run_daily_update


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_with_commit(
    root: Path, name: str, *, branch: str = "main", content: str = "v1\n"
) -> tuple[Path, Path, str]:
    bare = root / f"{name}.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", f"--initial-branch={branch}")
    seed = root / f"{name}_seed"
    subprocess.run(
        ["git", "clone", str(bare), str(seed)], capture_output=True, text=True, check=True
    )
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test User")
    (seed / "README.md").write_text(content, encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", "-u", "origin", branch)
    return bare, seed, _git(seed, "rev-parse", "HEAD")


def _push_commit(seed: Path, *, branch: str, content: str, msg: str) -> str:
    (seed / "README.md").write_text(content, encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", msg)
    _git(seed, "push", "origin", branch)
    return _git(seed, "rev-parse", "HEAD")


class _FakeRedis:
    def __init__(self, deleted: list[str]) -> None:
        self._deleted = deleted

    @staticmethod
    def scan_iter(match: str = "*", count: int = 1000) -> list[bytes]:
        _ = count
        return [f"{match}:k1".encode()]

    def delete(self, *keys: Any) -> int:
        self._deleted.extend(k.decode("utf-8") if isinstance(k, bytes) else str(k) for k in keys)
        return len(keys)


class _FakeESIndices:
    def __init__(self, deleted: list[str]) -> None:
        self._deleted = deleted

    @staticmethod
    def exists(index: str) -> bool:
        _ = index
        return True

    def delete(
        self, index: Any, ignore: Any = None, ignore_unavailable: bool = True
    ) -> dict[str, bool]:
        _ = ignore, ignore_unavailable
        if isinstance(index, (list, tuple)):
            self._deleted.extend(str(item) for item in index)
        else:
            self._deleted.append(str(index))
        return {"acknowledged": True}


class _FakeES:
    def __init__(self, deleted: list[str]) -> None:
        self.indices = _FakeESIndices(deleted)


class _FakeMilvus:
    def __init__(self, deleted: list[str]) -> None:
        self._deleted = deleted

    @staticmethod
    def has_collection(name: str) -> bool:
        _ = name
        return True

    def drop_collection(self, name: str) -> None:
        self._deleted.append(name)


def _seed_store_allocation(
    run_dir: Path,
    *,
    run_id: str,
    store_id: str,
    run_status: str = "completed",
) -> tuple[RunStore, MemoryStoreAllocation]:
    db_path = run_dir / "runtime" / "run_store.sqlite3"
    store = RunStore(db_path)
    store.register_run(run_id, "a" * 64, "b" * 64, "1", status=run_status)
    scope = ScopeIdentity(org="org1", space="", user="u1", agent="", session="")
    alloc = MemoryStoreAllocation(
        schema_version=1,
        memory_store_id=store_id,
        run_id=run_id,
        sample_id=1,
        sample_attempt=1,
        purpose="canonical_history_build",
        method_fingerprint="a" * 64,
        created_at="2026-12-01T02:00:00+00:00",
        scope=scope,
        redis=RedisMemoryLocator(
            url_identity="redis://127.0.0.1:16483",
            database=0,
            scope_prefix=f"prefix:{store_id}:",
        ),
        elasticsearch=ElasticsearchMemoryLocator(
            endpoint_identity="http://127.0.0.1:19200",
            indexes=(f"es_{store_id}_a", f"es_{store_id}_b", f"es_{store_id}_c"),
        ),
        milvus=MilvusMemoryLocator(
            uri_identity="http://127.0.0.1:19539",
            collections=(f"milvus_{store_id}_a", f"milvus_{store_id}_b", f"milvus_{store_id}_c"),
        ),
    )
    lifecycle = MemoryStoreLifecycle(store, ArtifactStore(run_dir / "artifacts"))
    lifecycle.ensure_allocation(alloc)
    return store, alloc


def _write_valid_report(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 1,
        "1_test_subject": {"subject_id": "agent_memory"},
        "2_config_group": {"config_group": "baseline_top50"},
        "3_question_results_and_accuracy": {"overall_accuracy": {}},
        "4_question_token_usage_by_stage": {"totals_by_stage": {}},
        "5_question_duration_by_stage": {"summary": {}},
        "6_cache_hit_rate_stats": {},
    }
    (run_dir / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")
    (run_dir / "daily_eval_report.md").write_text("# report\n", encoding="utf-8")
    (run_dir / "daily_eval_report.html").write_text("<html/>\n", encoding="utf-8")


class CacheProxyAndKeyPoolTests(unittest.TestCase):
    """Integration tests for ``CachedEmbeddingProxy`` and multi-key 429 cooldown isolation."""

    def test_cached_embedding_proxy_roundtrip_and_multi_key_429_isolation(self) -> None:
        embed_calls: list[list[str]] = []

        class _FakeEmbedUpstream:
            @staticmethod
            def post_json(
                url: str,
                *,
                headers: dict[str, str],
                payload: dict[str, Any],
                timeout: float,
            ) -> HttpResponse:
                _ = url, headers, timeout
                embed_calls.append(list(payload["input"]))
                data = [
                    {"object": "embedding", "index": idx, "embedding": [float(idx + 1), 0.25]}
                    for idx, _ in enumerate(payload["input"])
                ]
                return HttpResponse(200, {}, json.dumps({"data": data}).encode("utf-8"))

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            events = Path(tmp) / "events.jsonl"
            with mock.patch.dict(
                os.environ,
                {
                    "API_BASE": "http://127.0.0.1:9999/v1",
                    "MINI8_CACHE_DIR": str(cache_dir),
                    "MINI8_EMBED_DIGEST": "proxy-digest-1",
                    "MINI8_PROVIDER_KEYS": "sk-key-alpha,sk-key-beta",
                    "MINI8_LLM_RPM": "60000",
                },
                clear=False,
            ):
                rt.close_llm_stores()
                rt.close_vector_readers()
                proxy = rt.CachedEmbeddingProxy(
                    upstream_base_url="http://127.0.0.1:11434/v1",
                    expected_model="bge-m3",
                    dimensions=2,
                    event_log_path=events,
                    scope_provider=lambda: {"stage": "embedding"},
                    upstream_transport=_FakeEmbedUpstream(),
                )
                self.assertEqual(proxy.expected_model, "bge-m3")
                self.assertEqual(proxy.upstream_url, "http://127.0.0.1:11434/v1/embeddings")
                r1 = proxy.transport.post_json(
                    proxy.upstream_url,
                    headers={"X-MemEval-Stage": "embedding"},
                    payload={"model": "bge-m3", "input": ["hello", "world"]},
                    timeout=5.0,
                )
                r2 = proxy.transport.post_json(
                    proxy.upstream_url,
                    headers={"X-MemEval-Stage": "embedding"},
                    payload={"model": "bge-m3", "input": ["world", "hello"]},
                    timeout=5.0,
                )
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.header("X-MemEval-Cache-Status"), "miss")
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.header("X-MemEval-Cache-Status"), "hit")
                self.assertEqual(len(embed_calls), 1)

                # Verify multi-key pool isolates 429 cooldown to the offending key slot.
                keys_seen: list[str] = []

                class _Fake429Upstream:
                    @staticmethod
                    def post_json(
                        url: str,
                        *,
                        headers: dict[str, str],
                        payload: dict[str, Any],
                        timeout: float,
                    ) -> HttpResponse:
                        _ = url, payload, timeout
                        auth = headers.get("Authorization", "")
                        keys_seen.append(auth)
                        if len(keys_seen) == 1:
                            return HttpResponse(429, {"retry-after": "30"}, b"{}")
                        body = {
                            "id": "c-ok",
                            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                            "usage": {
                                "prompt_tokens": 2,
                                "completion_tokens": 1,
                                "total_tokens": 3,
                            },
                        }
                        return HttpResponse(200, {}, json.dumps(body).encode("utf-8"))

                transport = rt.LocalTransport(
                    upstream=_Fake429Upstream(),
                    event_log_path=Path(tmp) / "llm-events.jsonl",
                    llm_cache_mode="bypass",
                )
                llm_headers = {
                    "Authorization": "Bearer fallback",
                    "Content-Type": "application/json",
                    "X-MemEval-Stage": "answer",
                }
                first = transport.post_json(
                    "http://127.0.0.1:9999/v1/chat/completions",
                    headers=llm_headers,
                    payload={"model": "test-m", "messages": [{"role": "user", "content": "hi"}]},
                    timeout=5.0,
                )
                second = transport.post_json(
                    "http://127.0.0.1:9999/v1/chat/completions",
                    headers=llm_headers,
                    payload={"model": "test-m", "messages": [{"role": "user", "content": "hi"}]},
                    timeout=5.0,
                )
                self.assertEqual(first.status_code, 429)
                self.assertEqual(second.status_code, 200)
                self.assertEqual(len(set(keys_seen)), 2)


class DailyUpdateAndBackendPruneTests(unittest.TestCase):
    """Integration tests for ``run_daily_update`` and ``prune_reports_root`` backend deletion."""

    def test_update_dry_run_apply_idempotency_and_dirty_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports_root = root / "reports"
            work_dir = root / "env"
            venv_py = work_dir / "venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

            kit_origin, kit_seed, kit_v1 = _init_bare_with_commit(root, "kit", branch="master")
            sut_origin, sut_seed, sut_v1 = _init_bare_with_commit(root, "sut", branch="mem2.0")
            comp_origin, comp_seed, _ = _init_bare_with_commit(root, "Resurface", branch="main")

            kit_local = root / "mem_test_kit"
            sut_local = work_dir / "sut"
            subprocess.run(
                ["git", "clone", "-b", "master", str(kit_origin), str(kit_local)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "clone", "-b", "mem2.0", str(sut_origin), str(sut_local)],
                check=True,
                capture_output=True,
            )

            suite_yml = root / "suite.yml"
            sampling_path = (
                DEFAULT_SUITE_CONFIG.parent.parent / "sampling" / "multi_dataset_sampling.daily.yml"
            )
            suite_yml.write_text(
                f"""
suite_version: 1
timezone: Asia/Shanghai
defaults:
  sampling_config: {sampling_path}
  cutoffs: [50]
  primary_cutoff: 50
  workers: 1
  llm:
    model: test-llm
    endpoint: http://127.0.0.1:8000/v1
  embedding:
    model: test-emb
    endpoint: http://127.0.0.1:11434/v1
    dimensions: 1024
targets:
  - id: agent_memory__baseline_top50
    enabled: true
    subject_id: agent_memory
    subject_name: Agent Memory
    subject_type: agent_memory
    repository: {sut_origin}
    config_group: baseline_top50
  - id: resurface__default_top50
    enabled: true
    subject_id: resurface
    subject_name: Resurface
    subject_type: competitor
    repository: {comp_origin}
    config_group: resurface_default_top50
""",
                encoding="utf-8",
            )
            suite = load_suite_config(suite_yml)
            kit_v2 = _push_commit(kit_seed, branch="master", content="v2\n", msg="kit v2")
            sut_v2 = _push_commit(sut_seed, branch="mem2.0", content="v2\n", msg="sut v2")
            comp_v2 = _push_commit(comp_seed, branch="main", content="v2\n", msg="comp v2")

            reinstall_cmds: list[list[str]] = []

            def fake_run(
                cmd: list[str], *, cwd: Path | None = None
            ) -> subprocess.CompletedProcess[str]:
                if any("pip" in part for part in cmd):
                    reinstall_cmds.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, "installed", "")
                return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)

            dry = run_daily_update(
                suite=suite,
                apply=False,
                kit_dir=kit_local,
                sut_dir=sut_local,
                work_dir=work_dir,
                reports_root=reports_root,
                run_cmd=fake_run,
            )
            self.assertTrue(dry["ok"])
            self.assertEqual(_git(kit_local, "rev-parse", "HEAD"), kit_v1)
            self.assertEqual(_git(sut_local, "rev-parse", "HEAD"), sut_v1)

            applied = run_daily_update(
                suite=suite,
                apply=True,
                kit_dir=kit_local,
                sut_dir=sut_local,
                work_dir=work_dir,
                reports_root=reports_root,
                run_cmd=fake_run,
            )
            self.assertTrue(applied["ok"])
            self.assertEqual(_git(kit_local, "rev-parse", "HEAD"), kit_v2)
            self.assertEqual(_git(sut_local, "rev-parse", "HEAD"), sut_v2)
            self.assertEqual(_git(work_dir / "Resurface", "rev-parse", "HEAD"), comp_v2)
            self.assertEqual(len(reinstall_cmds), 1)

            # Dirty working tree fails closed.
            (sut_local / "README.md").write_text("dirty\n", encoding="utf-8")
            dirty_res = run_daily_update(
                suite=suite,
                apply=True,
                kit_dir=kit_local,
                sut_dir=sut_local,
                work_dir=work_dir,
                reports_root=reports_root,
                run_cmd=fake_run,
            )
            self.assertFalse(dirty_res["ok"])

    def test_prune_reports_root_deletes_expired_backends_and_protects_active_runs(self) -> None:
        deleted_redis: list[str] = []
        deleted_es: list[str] = []
        deleted_milvus: list[str] = []

        @contextmanager
        def fake_backends(_alloc: Any):
            yield SimpleNamespace(
                redis_client=_FakeRedis(deleted_redis),
                elasticsearch_client=_FakeES(deleted_es),
                milvus_client=_FakeMilvus(deleted_milvus),
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            done_id = "a" * 64
            active_id = "b" * 64
            expired_done = root / "2026-11-20" / "agent_memory__baseline_top50"
            _write_valid_report(expired_done)
            _seed_store_allocation(
                expired_done, run_id="run-old-done", store_id=done_id, run_status="completed"
            )

            expired_active = root / "2026-11-20" / "agent_memory__active"
            _write_valid_report(expired_active)
            _seed_store_allocation(
                expired_active,
                run_id="run-old-active",
                store_id=active_id,
                run_status="running",
            )

            res = prune_reports_root(
                root,
                keep_days=7,
                apply=True,
                as_of="2026-11-30",
                acquire_lock=False,
                backend_factory=fake_backends,
            )
            self.assertEqual(res["totals"]["stores_deleted"], 1)
            self.assertEqual(res["totals"]["stores_skipped_active"], 1)
            self.assertTrue(any(done_id in key for key in deleted_redis))
            self.assertIn(f"es_{done_id}_a", deleted_es)
            self.assertIn(f"milvus_{done_id}_a", deleted_milvus)
            self.assertFalse((expired_done / "runtime").exists())
            self.assertTrue((expired_done / PRUNED_MANIFEST_NAME).is_file())
            self.assertTrue((expired_active / "runtime" / "run_store.sqlite3").is_file())


if __name__ == "__main__":
    unittest.main()
