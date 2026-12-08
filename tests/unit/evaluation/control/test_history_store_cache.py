"""Unit and SQLite integration tests for Phase 73 ephemeral history-store snapshot reuse."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[4]
for entry in (str(ROOT / "template"), str(ROOT / "local-mini8")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import daily_diff
from evaluation.contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from evaluation.contracts.specs import canonical_sha256
from evaluation.control.canonical_launcher import (
    CanonicalLauncher,
    CanonicalRunIdentity,
    history_build_path,
    history_query_index_path,
)
from evaluation.control import history_store_cache as hsc
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.evaluation_jobs import EvaluationJobStore
from evaluation.storage.run_store import RunStore


def _base_memory_api() -> dict:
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
        "fulltext_store": {"default": {"target": "elasticsearch", "params": {"hosts": "http://127.0.0.1:9200", "index": "idx_a"}}},
        "vector_store": {"default": {"target": "milvus", "params": {"uri": "http://127.0.0.1:19530", "collection": "col_a", "dim": 1024}}},
        "query_parser": {"default": {"target": "simple", "params": {"llm": "rewrite", "rewrite_enabled": False}}},
        "fuser": {"default": {"target": "weighted_rrf", "params": {"fusion_rrf_k": 20}}},
        "retriever": {"default": {"target": "pipeline", "params": {"over_fetch_factor": 4, "rerank_max": 50}}},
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
        context_profile=ContextProfile(profile_id="default", source_variant="default", token_budget=None),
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
    def test_construction_fingerprint_invariant_to_retrieval_and_sensitive_to_construction(self) -> None:
        base_mem = _base_memory_api()
        common = dict(
            sut_commit="abc123456789",
            selection_manifest_sha256="f" * 64,
            backend_image="agent-memory-daily-backends:v2",
            construction_llm={"model": "DeepSeek-V4.1", "max_tokens": 4096, "thinking_enabled": False, "reasoning_effort": "", "temperature": 0.01},
            embedding={"model": "bge-m3:567m", "dimensions": 1024},
            infer_enabled=True,
            classifier="llm",
        )
        fp_base = hsc.compute_construction_fingerprint(memory_api=base_mem, **common)

        # Mutating retrieval, rerank, query_rewrite, QA retries, endpoints, and physical index names MUST NOT change fingerprint.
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
            hsc.compute_construction_fingerprint(memory_api=retrieval_tweaked, **common),
        )

        # Mutating sut_commit, dedup threshold, classifier, or construction model MUST change fingerprint.
        self.assertNotEqual(
            fp_base,
            hsc.compute_construction_fingerprint(memory_api=base_mem, **{**common, "sut_commit": "def987654321"}),
        )
        dedup_tweaked = deepcopy(base_mem)
        dedup_tweaked["evolver"]["default"]["params"]["dedup_high_similarity"] = 0.85
        self.assertNotEqual(
            fp_base,
            hsc.compute_construction_fingerprint(memory_api=dedup_tweaked, **common),
        )
        self.assertNotEqual(
            fp_base,
            hsc.compute_construction_fingerprint(memory_api=base_mem, **{**common, "classifier": "keyword"}),
        )

        # Eligibility fails closed for MCP or external Postgres/SQLite stores.
        self.assertEqual(hsc.is_construction_eligible_for_snapshot(base_mem, access_mode="sdk")[0], True)
        self.assertEqual(hsc.is_construction_eligible_for_snapshot(base_mem, access_mode="mcp")[0], False)
        pg_mem = deepcopy(base_mem)
        pg_mem["kv_store"]["default"]["target"] = "postgres"
        self.assertEqual(hsc.is_construction_eligible_for_snapshot(pg_mem, access_mode="sdk")[0], False)

    def test_publish_lookup_copy_isolation_lru_with_active_lease_and_disk_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "cache"
            policy = hsc.HistoryStoreReusePolicy(mode="read-write", max_snapshots=2, min_free_gb=0.0)

            def _make_source_run(name: str, run_id: str, history_ids: tuple[str, ...]) -> tuple[Path, Path]:
                rdir = root / name
                bdata = rdir / "backend-data"
                (bdata / "redis").mkdir(parents=True)
                (bdata / "redis" / "dump.rdb").write_bytes(b"REDIS-RDB-" + name.encode())
                for hid in history_ids:
                    bpath = rdir / "artifacts" / history_build_path(hid)
                    bpath.parent.mkdir(parents=True, exist_ok=True)
                    bpath.write_text(
                        json.dumps({"history_id": hid, "key_sessions": {"k1": ["s1"]}, "key2ids": {}}),
                        encoding="utf-8",
                    )
                return rdir, bdata

            r1, b1 = _make_source_run("run1", "daily-run-1", ("h1",))
            snap1 = hsc.publish_snapshot(
                cache_dir,
                construction_fingerprint="fp1",
                sut_commit="commit-a",
                backend_image="img:v2",
                source_run_id="daily-run-1",
                run_dir=r1,
                backend_data_dir=b1,
                expected_history_ids=("h1",),
                policy=policy,
            )
            self.assertIsNotNone(snap1)

            # Fail closed on mismatched sut_commit, backend_image, or missing history.
            self.assertIsNone(
                hsc.lookup_snapshot(cache_dir, "fp1", sut_commit="commit-b", backend_image="img:v2", expected_history_ids=("h1",))
            )
            self.assertIsNone(
                hsc.lookup_snapshot(cache_dir, "fp1", sut_commit="commit-a", backend_image="img:v3", expected_history_ids=("h1",))
            )
            self.assertIsNone(
                hsc.lookup_snapshot(cache_dir, "fp1", sut_commit="commit-a", backend_image="img:v2", expected_history_ids=("h1", "h2"))
            )

            # Valid lease + copy-on-read isolation: mutating copied dir must NOT mutate sealed snapshot.
            lease1 = hsc.lookup_snapshot(
                cache_dir, "fp1", sut_commit="commit-a", backend_image="img:v2", expected_history_ids=("h1",)
            )
            self.assertIsNotNone(lease1)
            assert lease1 is not None
            copied = hsc.copy_snapshot_backend_data(lease1.snapshot, root / "isolated-copy")
            (copied / "redis" / "dump.rdb").write_bytes(b"MUTATED")
            self.assertEqual(
                (lease1.snapshot.backend_data_dir / "redis" / "dump.rdb").read_bytes(),
                b"REDIS-RDB-run1",
            )

            # Publish fp2 and fp3 while fp1 holds an active consumer lease -> fp1 must NOT be evicted!
            time.sleep(0.02)
            r2, b2 = _make_source_run("run2", "daily-run-2", ("h1",))
            hsc.publish_snapshot(
                cache_dir,
                construction_fingerprint="fp2",
                sut_commit="commit-a",
                backend_image="img:v2",
                source_run_id="daily-run-2",
                run_dir=r2,
                backend_data_dir=b2,
                expected_history_ids=("h1",),
                policy=policy,
            )
            time.sleep(0.02)
            r3, b3 = _make_source_run("run3", "daily-run-3", ("h1",))
            hsc.publish_snapshot(
                cache_dir,
                construction_fingerprint="fp3",
                sut_commit="commit-a",
                backend_image="img:v2",
                source_run_id="daily-run-3",
                run_dir=r3,
                backend_data_dir=b3,
                expected_history_ids=("h1",),
                policy=policy,
            )
            # fp1 stayed alive because lease1 was active!
            self.assertTrue((hsc.history_stores_root(cache_dir) / "fp1").is_dir())
            lease1.close()

            # Once lease1 is released, LRU eviction removes the oldest snapshot down to max_snapshots=2.
            evicted = hsc.evict_lru_snapshots(cache_dir, max_snapshots=2)
            self.assertEqual(evicted, ["fp1"])
            self.assertFalse((hsc.history_stores_root(cache_dir) / "fp1").exists())

            # Free-space guard blocks publish when disk free space < min_free_gb.
            r4, b4 = _make_source_run("run4", "daily-run-4", ("h1",))
            strict_disk_policy = hsc.HistoryStoreReusePolicy(mode="read-write", max_snapshots=2, min_free_gb=999999.0)
            self.assertIsNone(
                hsc.publish_snapshot(
                    cache_dir,
                    construction_fingerprint="fp4",
                    sut_commit="commit-a",
                    backend_image="img:v2",
                    source_run_id="daily-run-4",
                    run_dir=r4,
                    backend_data_dir=b4,
                    expected_history_ids=("h1",),
                    policy=strict_disk_policy,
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
            snap_dir = hsc.publish_snapshot(
                cache_dir,
                construction_fingerprint="fp-reuse",
                sut_commit="commit-x",
                backend_image="img:v2",
                source_run_id="daily-source-run-abc",
                run_dir=src_run,
                backend_data_dir=bdata,
                expected_history_ids=("h1",),
                policy=hsc.HistoryStoreReusePolicy(mode="read-write", max_snapshots=2, min_free_gb=0.0),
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
                    return True

                @staticmethod
                def load_collection(*, collection_name: str) -> None:
                    loaded_collections.append(collection_name)

                @staticmethod
                def release_collection(*, collection_name: str) -> None:
                    return None

            launcher = CanonicalLauncher(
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
            launcher.prepare()

            job_store = EvaluationJobStore(run_store)
            jobs = job_store.list_jobs("daily-new-run-xyz")
            hist_jobs = [j for j in jobs if j.kind == "history_build"]
            query_jobs = [j for j in jobs if j.kind == "query_eval"]
            self.assertEqual(len(hist_jobs), 1)
            self.assertEqual(hist_jobs[0].status, "succeeded")
            self.assertEqual(len(query_jobs), 1)
            self.assertEqual(query_jobs[0].status, "queued")

            # Verify add_metrics.json marks status='reused' + inherited_source for daily_report.py & CanonicalLauncher,
            # materialized artifacts match canonical_launcher.history_build_path / history_query_index_path,
            # and runtime_scope.org binds to snapshot.source_run_id (not the new run_id!).
            am_path = new_exp / "canonical-worker" / "history_build" / hist_jobs[0].job_id / "add_metrics.json"
            am_doc = json.loads(am_path.read_text(encoding="utf-8"))
            self.assertEqual(am_doc["status"], "reused")
            self.assertIn("inherited_source", am_doc)
            self.assertTrue((new_exp / "artifacts" / history_build_path("h1")).is_file())
            self.assertTrue((new_exp / "artifacts" / history_query_index_path("h1")).is_file())
            self.assertEqual(
                json.loads((new_exp / "artifacts" / history_build_path("h1")).read_text(encoding="utf-8"))["build_mode"],
                "ephemeral_snapshot_reuse",
            )
            hist_art = json.loads(
                (new_exp / "artifacts" / launcher.artifacts.history_paths["h1"]).read_text(encoding="utf-8")  # type: ignore[union-attr]
            )
            self.assertEqual(hist_art["runtime_scope"]["org"], "eval:daily-source-run-abc:org1")
            reused_summary = launcher._collect_reuse_metrics()
            self.assertEqual(reused_summary["reused_history_count"], 1)

            # Claiming next job yields query_eval directly (history_build is skipped!),
            # and _job_environment uses source_run_id namespace + REDIS_HOST!
            claimed = job_store.claim("daily-new-run-xyz", "w1", 60.0)
            self.assertIsNotNone(claimed)
            assert claimed is not None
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
                env = launcher._job_environment(
                    run_id=launcher._reused_snapshot.source_run_id,  # type: ignore[union-attr]
                    history_id="h1",
                    sample_id=0,
                    attempt=1,
                )
            self.assertTrue(env["REDIS_URL"].startswith("redis://172.17.0.9:6379/"))
            expected_prefix = f"canon_{canonical_sha256('daily-source-run-abc')[:10]}"
            # _job_environment hashes raw run_id UTF-8 bytes
            import hashlib

            raw_prefix = f"canon_{hashlib.sha256(b'daily-source-run-abc').hexdigest()[:10]}"
            self.assertTrue(env["ES_FULLTEXT_INDEX"].startswith(raw_prefix))
            self.assertTrue(env["MEM2_MILVUS_COLLECTION"].startswith(raw_prefix))
            # On-demand Milvus loader loads source collections once per history and deduplicates repeats.
            launcher._ensure_reused_history_loaded("h1", env)
            launcher._ensure_reused_history_loaded("h1", env)
            self.assertEqual(len(loaded_collections), 3)
            self.assertTrue(all(name.startswith(raw_prefix) for name in loaded_collections))
            del expected_prefix

    def test_daily_diff_marks_write_not_comparable_when_history_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "base"
            head_dir = root / "head"
            base_dir.mkdir()
            head_dir.mkdir()

            def _rep(reused: int, ack_p95: float) -> dict:
                return {
                    "1_test_subject": {"subject_id": "agent_memory", "subject_name": "Agent Memory", "commit": "abc123", "selection": {"selection_key": "daily-422"}},
                    "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
                    "3_question_results_and_accuracy": {
                        "primary_cutoff": 50,
                        "overall_accuracy": {"planned_questions": 1, "succeeded_questions": 1, "overall_mean_score_percent": 80.0, "binary_accuracy_percent": 80.0},
                        "questions": [{"source_id": "longmemeval", "query_id": "q1", "canonical_family": "f1", "status": "succeeded", "primary_metric_value": 0.8, "judge_passed": True}],
                    },
                    "4_question_token_usage_by_stage": {"totals_by_stage": {"all_llm": {"total_tokens": 10}, "all_embedding": {"total_tokens": 10}}},
                    "5_question_duration_by_stage": {
                        "latency_profile": {
                            "write": {
                                "write_mode": "sync",
                                "reused_histories_count": reused,
                                "add_ack_ms": {"count": 100, "p50": 50.0, "p95": ack_p95},
                            },
                            "retrieval": {"net_ms": {"count": 1, "p50": 100.0, "p95": 100.0}},
                            "user_e2e": {"net_seconds": {"count": 1, "p50": 1.0, "p95": 1.0}},
                        }
                    },
                    "6_cache_hit_rate_stats": {"llm_cache": {"hit_rate_percent": 0.0}, "embedding_cache": {"item_hit_rate_percent": 0.0}},
                }

            (base_dir / "daily_eval_report.json").write_text(json.dumps(_rep(0, 100.0)), encoding="utf-8")
            (head_dir / "daily_eval_report.json").write_text(json.dumps(_rep(108, 9999.0)), encoding="utf-8")
            diff = daily_diff.diff_runs(base_dir, head_dir)
            w = diff["latency_comparison"]["write"]
            self.assertTrue(w["not_comparable_due_to_history_reuse"])
            self.assertEqual(w["comparability_status"], "not_comparable_due_to_history_reuse")
            self.assertEqual(w["head_reused_histories"], 108)
            self.assertFalse(any(r["rule"] == "max_add_turn_p95_increase_pct" for r in diff["regression_gate"]["triggered_rules"]))


if __name__ == "__main__":
    unittest.main()
