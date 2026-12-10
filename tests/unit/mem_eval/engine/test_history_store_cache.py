"""Unit and SQLite integration tests for ephemeral history-store snapshot reuse."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest import mock

from mem_eval.common.contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from mem_eval.engine.launcher import (
    CanonicalLauncher,
    CanonicalLauncherConfig,
    CanonicalRunIdentity,
    history_build_path,
    history_query_index_path,
)
from mem_eval.engine.lifecycle import (
    ConstructionFingerprintInput,
    HistoryStoreReusePolicy,
    PublishSnapshotRequest,
    compute_construction_fingerprint,
    copy_snapshot_backend_data,
    evict_lru_snapshots,
    history_stores_root,
    is_construction_eligible_for_snapshot,
    lookup_snapshot,
    publish_snapshot,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJobStore
from mem_eval.storage.run_store import RunStore


def _base_memory_api() -> dict[str, Any]:
    return {
        "globals": {
            "add_infer": True,
            "vector_enabled": True,
            "rerank_enabled": False,
            "embedder_dim": 1024,
            "llm_base_url": "http://127.0.0.1:8000/v1",
            "llm_api_key": "secret-a",
            "qa_llm_max_attempts": 6,
            "query_rewrite_llm_max_attempts": 1,
            "log_level": "WARNING",
        },
        "llm": {
            "default": {"target": "evaluation_llm", "params": {"stage": "extract"}},
            "dedup": {"target": "evaluation_llm", "params": {"stage": "dedup.single"}},
            "dedup_batch": {"target": "evaluation_llm", "params": {"stage": "dedup.batch"}},
            "merge": {"target": "evaluation_llm", "params": {"stage": "merge"}},
            "classify": {"target": "evaluation_llm", "params": {"stage": "extract"}},
            "rewrite": {"target": "evaluation_llm", "params": {"stage": "query_rewrite"}},
        },
        "extractor": {"default": {"target": "llm", "params": {"llm": "default"}}},
        "classifier": {"default": {"target": "llm", "params": {"llm": "classify"}}},
        "evolver": {
            "default": {
                "target": "orchestrating_evaluation",
                "params": {
                    "dedup_single_llm": "dedup",
                    "dedup_batch_llm": "dedup_batch",
                    "merge_llm": "merge",
                    "dedup_medium_similarity": 0.7,
                    "dedup_high_similarity": 0.9,
                },
            }
        },
        "kv_store": {"default": {"target": "redis", "params": {"url": "redis://127.0.0.1:6379/0"}}},
        "fulltext_store": {
            "default": {
                "target": "elasticsearch",
                "params": {"hosts": "http://127.0.0.1:9200", "index": "idx_a"},
            }
        },
        "vector_store": {
            "default": {
                "target": "milvus",
                "params": {
                    "uri": "http://127.0.0.1:19530",
                    "collection": "col_a",
                    "dim": 1024,
                },
            }
        },
        "query_parser": {
            "default": {"target": "simple", "params": {"llm": "rewrite", "rewrite_enabled": False}}
        },
        "fuser": {"default": {"target": "weighted_rrf", "params": {"fusion_rrf_k": 20}}},
        "retriever": {
            "default": {"target": "pipeline", "params": {"over_fetch_factor": 4, "rerank_max": 50}}
        },
        "reranker": {"default": {"target": "api", "params": {"reranker_model": "bge-reranker"}}},
    }


def _make_bundle(history_id: str = "h1", query_id: str = "q1") -> SelectedBenchmarkBundle:
    event = HistoryEvent(
        event_id="s1:0",
        turn_id="0",
        session_id="s1",
        role="user",
        content="I love hiking in Colorado.",
        timestamp="2026-01-01T00:00:00Z",
    )
    history = HistoryCase(
        history_id=history_id,
        dataset_id="longmemeval",
        source_version="v1",
        context_profile_id="default",
        scope_org="org1",
        scope_user="u1",
        events=(event,),
    )
    query = QueryCase(
        query_id=query_id,
        history_id=history_id,
        question="Where do I love hiking?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single-session-user",
        answer_session_ids=("s1",),
        evidence_event_ids=("s1:0",),
        evaluation=EvaluationSpec(
            profile_id="longmemeval",
            qa_prompt_profile_id="longmemeval_default",
            reference_answers=("Colorado",),
        ),
    )
    return SelectedBenchmarkBundle(
        source_id="longmemeval",
        source_version="v1",
        mapping_version="m1",
        context_profile=ContextProfile(
            profile_id="default", source_variant="default", token_budget=None
        ),
        sampling_algorithm_version="v1",
        histories=(history,),
        queries=(query,),
        diagnostics=SelectionDiagnostics(
            requested_query_count_by_family={"single_fact_recall": 1},
            eligible_query_count_by_family={"single_fact_recall": 1},
            actual_query_count_by_family={"single_fact_recall": 1},
            candidate_history_count_by_family={"single_fact_recall": 1},
            selected_history_count_by_family={"single_fact_recall": 1},
            selected_history_count=1,
            history_reuse_count=0,
            sampling_algorithm_version="v1",
            mapping_version="m1",
            context_profile_id="default",
            random_tie_break_digest="0" * 64,
        ),
    )


class HistoryStoreCacheTests(unittest.TestCase):
    def test_construction_fingerprint_invariant_to_retrieval_and_sensitive_to_construction(
        self,
    ) -> None:
        base_mem = _base_memory_api()
        base_kwargs: dict[str, Any] = {
            "sut_commit": "abc123456789",
            "selection_manifest_sha256": "f" * 64,
            "backend_image": "agent-memory-daily-backends:v2",
            "construction_llm": {
                "model": "DeepSeek-V4.1",
                "max_tokens": 4096,
                "thinking_enabled": False,
                "reasoning_effort": "",
                "temperature": 0.01,
            },
            "embedding": {"model": "bge-m3:567m", "dimensions": 1024},
            "infer_enabled": True,
            "classifier": "llm",
        }
        fp_base = compute_construction_fingerprint(
            ConstructionFingerprintInput(memory_api=base_mem, **base_kwargs)
        )

        # Mutating retrieval, rerank, query_rewrite, QA retries, endpoints,
        # and physical index names MUST NOT change fingerprint.
        retrieval_tweaked = deepcopy(base_mem)
        retrieval_tweaked["globals"]["rerank_enabled"] = True
        retrieval_tweaked["globals"]["qa_llm_max_attempts"] = 99
        retrieval_tweaked["globals"]["llm_base_url"] = "http://other:9999/v1"
        retrieval_tweaked["query_parser"]["default"]["params"]["rewrite_enabled"] = True
        retrieval_tweaked["fuser"]["default"]["params"]["fusion_rrf_k"] = 60
        retrieval_tweaked["retriever"]["default"]["params"]["rerank_max"] = 100
        retrieval_tweaked["reranker"]["default"]["params"]["reranker_model"] = "other-rerank"
        retrieval_tweaked["vector_store"]["default"]["params"]["collection"] = "col_b"
        retrieval_tweaked["fulltext_store"]["default"]["params"]["index"] = "idx_b"
        retrieval_tweaked["kv_store"]["default"]["params"]["url"] = "redis://172.17.0.5:6379/3"
        self.assertEqual(
            fp_base,
            compute_construction_fingerprint(
                ConstructionFingerprintInput(memory_api=retrieval_tweaked, **base_kwargs)
            ),
        )

        # Mutating sut_commit, dedup threshold, or classifier MUST change fingerprint.
        self.assertNotEqual(
            fp_base,
            compute_construction_fingerprint(
                ConstructionFingerprintInput(
                    memory_api=base_mem, **{**base_kwargs, "sut_commit": "def987654321"}
                )
            ),
        )
        dedup_tweaked = deepcopy(base_mem)
        dedup_tweaked["evolver"]["default"]["params"]["dedup_high_similarity"] = 0.85
        self.assertNotEqual(
            fp_base,
            compute_construction_fingerprint(
                ConstructionFingerprintInput(memory_api=dedup_tweaked, **base_kwargs)
            ),
        )
        self.assertNotEqual(
            fp_base,
            compute_construction_fingerprint(
                ConstructionFingerprintInput(
                    memory_api=base_mem, **{**base_kwargs, "classifier": "keyword"}
                )
            ),
        )

        # Eligibility fails closed for MCP or external Postgres/SQLite stores.
        self.assertTrue(is_construction_eligible_for_snapshot(base_mem, access_mode="sdk")[0])
        self.assertFalse(is_construction_eligible_for_snapshot(base_mem, access_mode="mcp")[0])
        pg_mem = deepcopy(base_mem)
        pg_mem["kv_store"]["default"]["target"] = "postgres"
        self.assertFalse(is_construction_eligible_for_snapshot(pg_mem, access_mode="sdk")[0])

    def test_publish_lookup_copy_isolation_lru_with_active_lease_and_disk_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "cache"
            policy = HistoryStoreReusePolicy(mode="read-write", max_snapshots=2, min_free_gb=0.0)

            def _make_source_run(name: str, history_ids: tuple[str, ...]) -> tuple[Path, Path]:
                rdir = root / name
                bdata = rdir / "backend-data"
                (bdata / "redis").mkdir(parents=True)
                (bdata / "redis" / "dump.rdb").write_bytes(b"REDIS-RDB-" + name.encode())
                for hid in history_ids:
                    bpath = rdir / "artifacts" / history_build_path(hid)
                    bpath.parent.mkdir(parents=True, exist_ok=True)
                    bpath.write_text(
                        json.dumps(
                            {"history_id": hid, "key_sessions": {"k1": ["s1"]}, "key2ids": {}}
                        ),
                        encoding="utf-8",
                    )
                return rdir, bdata

            r1, b1 = _make_source_run("run1", ("h1",))
            snap1 = publish_snapshot(
                cache_dir,
                PublishSnapshotRequest(
                    construction_fingerprint="fp1",
                    sut_commit="commit-a",
                    backend_image="img:v2",
                    source_run_id="daily-run-1",
                    run_dir=r1,
                    backend_data_dir=b1,
                    expected_history_ids=("h1",),
                    policy=policy,
                ),
            )
            self.assertIsNotNone(snap1)

            # Fail closed on mismatched sut_commit, backend_image, or missing history.
            self.assertIsNone(
                lookup_snapshot(
                    cache_dir,
                    "fp1",
                    sut_commit="commit-b",
                    backend_image="img:v2",
                    expected_history_ids=("h1",),
                )
            )
            self.assertIsNone(
                lookup_snapshot(
                    cache_dir,
                    "fp1",
                    sut_commit="commit-a",
                    backend_image="img:v3",
                    expected_history_ids=("h1",),
                )
            )
            self.assertIsNone(
                lookup_snapshot(
                    cache_dir,
                    "fp1",
                    sut_commit="commit-a",
                    backend_image="img:v2",
                    expected_history_ids=("h1", "h2"),
                )
            )

            # Valid lease + copy-on-read isolation: mutating copied dir must NOT mutate snapshot.
            lease1 = lookup_snapshot(
                cache_dir,
                "fp1",
                sut_commit="commit-a",
                backend_image="img:v2",
                expected_history_ids=("h1",),
            )
            self.assertIsNotNone(lease1)
            if lease1 is None:
                self.fail("expected valid snapshot lease")
            copied = copy_snapshot_backend_data(lease1.snapshot, root / "isolated-copy")
            (copied / "redis" / "dump.rdb").write_bytes(b"MUTATED")
            self.assertEqual(
                (lease1.snapshot.backend_data_dir / "redis" / "dump.rdb").read_bytes(),
                b"REDIS-RDB-run1",
            )

            # Publish fp2 and fp3 while fp1 holds an active consumer lease -> fp1 stays alive!
            time.sleep(0.02)
            r2, b2 = _make_source_run("run2", ("h1",))
            publish_snapshot(
                cache_dir,
                PublishSnapshotRequest(
                    construction_fingerprint="fp2",
                    sut_commit="commit-a",
                    backend_image="img:v2",
                    source_run_id="daily-run-2",
                    run_dir=r2,
                    backend_data_dir=b2,
                    expected_history_ids=("h1",),
                    policy=policy,
                ),
            )
            time.sleep(0.02)
            r3, b3 = _make_source_run("run3", ("h1",))
            publish_snapshot(
                cache_dir,
                PublishSnapshotRequest(
                    construction_fingerprint="fp3",
                    sut_commit="commit-a",
                    backend_image="img:v2",
                    source_run_id="daily-run-3",
                    run_dir=r3,
                    backend_data_dir=b3,
                    expected_history_ids=("h1",),
                    policy=policy,
                ),
            )
            self.assertTrue((history_stores_root(cache_dir) / "fp1").is_dir())
            lease1.close()

            # Once lease1 is released, LRU eviction removes oldest snapshot down to max_snapshots=2.
            evicted = evict_lru_snapshots(cache_dir, max_snapshots=2)
            self.assertEqual(evicted, ["fp1"])
            self.assertFalse((history_stores_root(cache_dir) / "fp1").exists())

            # Free-space guard blocks publish when disk free space < min_free_gb.
            r4, b4 = _make_source_run("run4", ("h1",))
            strict_disk_policy = HistoryStoreReusePolicy(
                mode="read-write", max_snapshots=2, min_free_gb=999999.0
            )
            self.assertIsNone(
                publish_snapshot(
                    cache_dir,
                    PublishSnapshotRequest(
                        construction_fingerprint="fp4",
                        sut_commit="commit-a",
                        backend_image="img:v2",
                        source_run_id="daily-run-4",
                        run_dir=r4,
                        backend_data_dir=b4,
                        expected_history_ids=("h1",),
                        policy=strict_disk_policy,
                    ),
                )
            )

    def test_canonical_launcher_skips_history_build_and_uses_source_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "cache"
            bundle = _make_bundle("h1", "q1")
            src_run = root / "src"
            bdata = src_run / "backend-data"
            (bdata / "redis").mkdir(parents=True)
            bpath = src_run / "artifacts" / history_build_path("h1")
            bpath.parent.mkdir(parents=True, exist_ok=True)
            bpath.write_text(
                json.dumps({"history_id": "h1", "key_sessions": {"k1": ["s1"]}, "key2ids": {}}),
                encoding="utf-8",
            )
            qipath = src_run / "artifacts" / history_query_index_path("h1")
            qipath.parent.mkdir(parents=True, exist_ok=True)
            qipath.write_text(json.dumps({"history_id": "h1", "units": 3}), encoding="utf-8")
            snap_dir = publish_snapshot(
                cache_dir,
                PublishSnapshotRequest(
                    construction_fingerprint="fp-reuse",
                    sut_commit="commit-x",
                    backend_image="img:v2",
                    source_run_id="daily-source-run-abc",
                    run_dir=src_run,
                    backend_data_dir=bdata,
                    expected_history_ids=("h1",),
                    policy=HistoryStoreReusePolicy(
                        mode="read-write", max_snapshots=2, min_free_gb=0.0
                    ),
                ),
            )
            self.assertIsNotNone(snap_dir)

            new_exp = root / "new_exp"
            new_exp.mkdir()
            run_store = RunStore(new_exp / "runtime" / "run_store.sqlite3")
            artifact_store = ArtifactStore(new_exp / "artifacts")
            identity = CanonicalRunIdentity(
                run_id="daily-new-run-xyz",
                attempt_id="1",
                method_fingerprint="m" * 64,
                deployment_id="d" * 64,
            )
            loaded_collections: list[str] = []

            class _FakeMilvus:
                @staticmethod
                def has_collection(*, collection_name: str) -> bool:
                    _ = collection_name
                    return True

                @staticmethod
                def load_collection(*, collection_name: str) -> None:
                    loaded_collections.append(collection_name)

                @staticmethod
                def release_collection(*, collection_name: str) -> None:
                    _ = collection_name

            launcher = CanonicalLauncher(
                CanonicalLauncherConfig(
                    identity=identity,
                    run_store=run_store,
                    artifact_store=artifact_store,
                    experiment_root=new_exp,
                    selections={"longmemeval": bundle},
                    frozen_manifest_sha256="a" * 64,
                    job_worker_command=(sys.executable, "-c", "pass"),
                    workers=1,
                    lease_seconds=60.0,
                    reused_history_store_dir=snap_dir,
                    milvus_client_factory=lambda _uri: _FakeMilvus(),
                )
            )
            launcher.prepare()

            job_store = EvaluationJobStore(run_store)
            jobs = job_store.list_jobs("daily-new-run-xyz")
            hist_jobs = [job for job in jobs if job.kind == "history_build"]
            query_jobs = [job for job in jobs if job.kind == "query_eval"]
            self.assertEqual(len(hist_jobs), 1)
            self.assertEqual(hist_jobs[0].status, "succeeded")
            self.assertEqual(len(query_jobs), 1)
            self.assertEqual(query_jobs[0].status, "queued")

            am_path = (
                new_exp
                / "canonical-worker"
                / "history_build"
                / hist_jobs[0].job_id
                / "add_metrics.json"
            )
            am_doc = json.loads(am_path.read_text(encoding="utf-8"))
            self.assertEqual(am_doc["status"], "reused")
            self.assertIn("inherited_source", am_doc)
            self.assertTrue((new_exp / "artifacts" / history_build_path("h1")).is_file())
            self.assertTrue((new_exp / "artifacts" / history_query_index_path("h1")).is_file())
            self.assertEqual(
                json.loads(
                    (new_exp / "artifacts" / history_build_path("h1")).read_text(encoding="utf-8")
                )["build_mode"],
                "ephemeral_snapshot_reuse",
            )
            if launcher.artifacts is None:
                self.fail("expected launcher artifacts after prepare()")
            hist_art = json.loads(
                (new_exp / "artifacts" / launcher.artifacts.history_paths["h1"]).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(hist_art["runtime_scope"]["org"], "eval:daily-source-run-abc:org1")
            # pylint: disable=protected-access
            reused_summary = launcher._collect_reuse_metrics()
            # pylint: enable=protected-access
            self.assertEqual(reused_summary["reused_history_count"], 1)

            claimed = job_store.claim("daily-new-run-xyz", "w1", 60.0)
            self.assertIsNotNone(claimed)
            if claimed is None:
                self.fail("expected claimed query_eval job")
            self.assertEqual(claimed.kind, "query_eval")
            with mock.patch.dict(
                os.environ,
                {
                    "REDIS_HOST": "172.17.0.9",
                    "REDIS_PORT": "6379",
                    "MILVUS_LOW": "http://172.17.0.9:19530",
                    "MILVUS_HIGH": "http://172.17.0.9:19530",
                },
                clear=False,
            ):
                # pylint: disable=protected-access
                if launcher._reused_snapshot is None:
                    self.fail("expected reused snapshot on launcher")
                env = launcher._job_environment(
                    run_id=launcher._reused_snapshot.source_run_id,
                    history_id="h1",
                    sample_id=0,
                    attempt=1,
                )
                # pylint: enable=protected-access
            self.assertTrue(env["REDIS_URL"].startswith("redis://172.17.0.9:6379/"))
            raw_prefix = f"canon_{hashlib.sha256(b'daily-source-run-abc').hexdigest()[:10]}"
            self.assertTrue(env["ES_FULLTEXT_INDEX"].startswith(raw_prefix))
            self.assertTrue(env["MEM2_MILVUS_COLLECTION"].startswith(raw_prefix))
            # pylint: disable=protected-access
            launcher._ensure_reused_history_loaded("h1", env)
            launcher._ensure_reused_history_loaded("h1", env)
            # pylint: enable=protected-access
            self.assertEqual(len(loaded_collections), 3)
            self.assertTrue(all(name.startswith(raw_prefix) for name in loaded_collections))


if __name__ == "__main__":
    unittest.main()
