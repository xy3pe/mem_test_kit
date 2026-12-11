"""Integration tests for canonical worker execution, reuse routing, and metrics collection."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mem_eval.common.contracts.dataset_types import DatasetScope
from mem_eval.engine.jiuwen_config import prepare_jiuwen_arms
from mem_eval.engine.launcher import (
    collect_add_metrics,
    history_build_path,
    query_result_path,
)
from mem_eval.engine.lifecycle import (
    AllocationEnvironmentSpec,
    allocation_from_environment,
)
from mem_eval.engine.workers.canonical_worker import (
    HistoryJobContext,
    collect_query_usage,
    ranked_event_sessions,
    run_history_job,
    run_history_reuse_job,
    run_query_job,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.observer import snapshot_value
from tests.integration.mem_eval.engine._launcher_helpers import (
    LONGMEMEVAL_BASE_CONFIG,
    QueryJobFixtureSpec,
    jiuwen_config_runtime,
    jiuwen_search_types,
    make_launcher,
    make_selection,
    write_query_job_inputs,
)

_SOURCE_ENV = {
    "REDIS_URL": "redis://127.0.0.1:6379/5",
    "ES_URL": "http://127.0.0.1:9200",
    "ES_FULLTEXT_INDEX": "source_l2",
    "ES_FULLTEXT_INDEX_L0": "source_l0",
    "ES_FULLTEXT_INDEX_L1": "source_l1",
    "MEM_EVAL_MILVUS_URI": "http://127.0.0.1:19530",
    "MEM_EVAL_MILVUS_COLLECTION": "source_c2",
    "MEM_EVAL_MILVUS_COLLECTION_L0": "source_c0",
    "MEM_EVAL_MILVUS_COLLECTION_L1": "source_c1",
    "SUT_COMMIT": "c" * 40,
}


class CanonicalLauncherRunTests(unittest.TestCase):
    """Verify history build, rewrite reuse, query evaluation, usage accounting, and worker env."""

    def test_first_native_add_failure_keeps_durable_usage_and_wall_time(self) -> None:
        bundle = make_selection("longmemeval")
        history = bundle.histories[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history_path = root / "history.json"
            history_path.write_text(
                json.dumps(
                    {
                        "source_id": bundle.source_id,
                        "history": snapshot_value(history),
                        "runtime_scope": {"org": "eval", "user": "h1"},
                        "sample_id": 1,
                    }
                ),
                encoding="utf-8",
            )
            job_path = root / "job.json"
            job_path.write_text(
                json.dumps({"job": {"kind": "history_build", "history_id": history.history_id}}),
                encoding="utf-8",
            )
            args = SimpleNamespace(
                history_artifact=history_path,
                job_file=job_path,
                artifact_root=root / "artifacts",
                output_dir=root / "output",
                run_id="failed-add",
                method_fingerprint="f" * 64,
                attempt="1",
            )
            client = Mock()
            client.add.side_effect = RuntimeError("provider failed")
            client.status.return_value = SimpleNamespace(observation_watermark=1)
            client.read_observations.return_value = []
            observed_usage = {
                "embedding": {
                    "upstream": {"attempts": 1, "missing_usage": 1, "total_tokens": 0},
                }
            }
            config = SimpleNamespace(spec=SimpleNamespace(kind="mnemotree"))
            with (
                patch(
                    "mem_eval.engine.workers.canonical_worker.load_comparison_configs",
                    return_value=(config, None),
                ),
                patch(
                    "mem_eval.engine.workers.canonical_history.build_memory_sut",
                    return_value=client,
                ),
                patch(
                    "mem_eval.engine.workers.canonical_history.usage_from_sut_observations",
                    return_value=observed_usage,
                ),
                self.assertRaisesRegex(RuntimeError, "provider failed"),
            ):
                run_history_job(args)
            path = root / "output/add_metrics.json"
            self.assertTrue(path.is_file(), "first failed Add must produce durable cost evidence")
            metrics = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(metrics["status"], "failed")
            self.assertEqual(metrics["usage"], observed_usage)
            self.assertGreater(metrics["wall_ms"], 0)
            self.assertEqual(metrics["turns"], [])
            client.add.assert_called_once()
            client.read_observations.assert_called_once()

    def test_add_report_includes_failed_history_usage_and_deferred_cost_once(self) -> None:
        def usage(tokens: int, missing: int = 0) -> dict[str, object]:
            return {
                "embedding": {
                    "upstream": {
                        "attempts": 1,
                        "retries": 0,
                        "missing_usage": missing,
                        "prompt_tokens": tokens,
                        "completion_tokens": 0,
                        "total_tokens": tokens,
                    }
                }
            }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            jobs = (
                SimpleNamespace(kind="history_build", job_id="completed", status="succeeded"),
                SimpleNamespace(kind="history_build", job_id="failed", status="failed"),
            )
            rows = {
                "completed": {
                    "history_id": "h1",
                    "source_id": "longmemeval",
                    "status": "completed",
                    "wall_ms": 30,
                    "turns": [{"wall_ms": 10, "usage": usage(5)}],
                    "usage": usage(12),
                    "deferred_build_usage": usage(7),
                },
                "failed": {
                    "history_id": "h2",
                    "source_id": "longmemeval",
                    "status": "failed",
                    "wall_ms": 20,
                    "turns": [{"wall_ms": 10, "usage": {}}],
                    "usage": usage(3, missing=1),
                },
            }
            for name, row in rows.items():
                path = root / "canonical-worker/history_build" / name / "add_metrics.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(row), encoding="utf-8")
            result = collect_add_metrics(jobs, {}, root)["longmemeval"]
            counts = result["usage"]["embedding"]["upstream"]
            self.assertEqual(counts["total_tokens"], 15)
            self.assertEqual(counts["missing_usage"], 1)
            self.assertEqual(counts["attempts"], 2)
            self.assertEqual(result["status_counts"], {"failed": 1, "succeeded": 1})

    def test_rewrite_arm_requires_explicit_source_store_reuse(self) -> None:
        bundle = make_selection("longmemeval")
        with tempfile.TemporaryDirectory() as directory, jiuwen_config_runtime():
            root = Path(directory)
            schema = root / "schema.json"
            schema.write_text(
                '[{"entity_type":"person","dynamic_property":{"fact":{"desc":"A fact"}}}]',
                encoding="utf-8",
            )
            prepare_jiuwen_arms(LONGMEMEVAL_BASE_CONFIG, schema, root)
            history_path = root / "history.json"
            history_path.write_text(
                json.dumps(
                    {
                        "history": snapshot_value(bundle.histories[0]),
                        "runtime_scope": {"org": "eval", "user": "h1"},
                        "sample_id": 1,
                    }
                ),
                encoding="utf-8",
            )
            job_path = root / "job.json"
            job_path.write_text(
                json.dumps(
                    {"job": {"kind": "history_build", "history_id": bundle.histories[0].history_id}}
                ),
                encoding="utf-8",
            )
            args = SimpleNamespace(
                history_artifact=history_path,
                job_file=job_path,
                artifact_root=root / "artifacts",
                output_dir=root / "output",
                memory_config=root / "jiuwen-st-rewrite.yml",
            )
            with patch("mem_eval.engine.workers.canonical_history.EvalHarness") as harness:
                with self.assertRaisesRegex(ValueError, "requires --reuse-result-root"):
                    run_history_job(args)
                harness.assert_not_called()

    def test_rewrite_history_reuse_never_calls_add_and_uses_source_scope(self) -> None:
        bundle = make_selection("longmemeval")
        history = bundle.histories[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            class_payload = {
                "schema_version": 2,
                "source_id": "longmemeval",
                "history": snapshot_value(history),
                "runtime_scope": {
                    "org": "eval:rewrite-run:longmemeval",
                    "user": history.scope_user,
                },
                "sample_id": 7,
                "queries": [],
            }
            history_path = root / "history.json"
            history_path.write_text(json.dumps(class_payload), encoding="utf-8")
            job_path = root / "job.json"
            job_path.write_text(
                json.dumps({"job": {"kind": "history_build", "history_id": history.history_id}}),
                encoding="utf-8",
            )
            output_dir = root / "output"
            artifact_root = root / "artifacts"
            run_store = RunStore(root / "run-store.sqlite3")
            run_store.register_run("rewrite-run", "f" * 64, "deployment", "1", status="running")
            with patch.dict(os.environ, _SOURCE_ENV, clear=False):
                allocation = allocation_from_environment(
                    AllocationEnvironmentSpec(
                        run_id="source-run",
                        sample_id=7,
                        sample_attempt=1,
                        scope=DatasetScope(
                            org="eval:source-run:longmemeval",
                            user=history.scope_user,
                        ),
                        method_fingerprint="a" * 64,
                        purpose="canonical_history_build",
                    )
                )
                reuse = SimpleNamespace(
                    allocation=allocation,
                    memory_store_id=allocation.memory_store_id,
                    build_payload={
                        "history_id": history.history_id,
                        "source_id": "longmemeval",
                        "sample_id": 7,
                        "runtime_scope": {
                            "org": allocation.scope.org,
                            "user": allocation.scope.user,
                        },
                        "sut_scope": {"store_id": allocation.memory_store_id},
                        "key2ids": {history.events[0].event_id: ["unit-1"]},
                        "key_sessions": {
                            history.events[0].event_id: [history.events[0].session_id]
                        },
                        "persisted_units": [{"id": "unit-1", "content": "memory"}],
                        "observer": {},
                        "provenance": {
                            "sut_commit": "c" * 40,
                            "adapter_contract_version": "mem-eval-sut-v1",
                            "private_boundaries": [],
                        },
                        "allocation": snapshot_value(allocation),
                        "manifest_sha256": "d" * 64,
                        "add_infer": True,
                        "seeded_event_count": 1,
                    },
                    source_add_metrics={
                        "history_id": history.history_id,
                        "source_id": "longmemeval",
                        "status": "completed",
                        "wall_ms": 123.0,
                        "turns": [],
                        "usage": {},
                    },
                    evidence=lambda live: {
                        "kind": "canonical-history-reuse",
                        "source_run_id": "source-run",
                        "source_history_id": history.history_id,
                        "memory_store_id": allocation.memory_store_id,
                        "live_measurements": live,
                    },
                )
                args = SimpleNamespace(
                    history_artifact=history_path,
                    job_file=job_path,
                    artifact_root=artifact_root,
                    output_dir=output_dir,
                    memory_config=root / "jiuwen-st-rewrite.yml",
                    run_store=run_store.database_path,
                    run_id="rewrite-run",
                    method_fingerprint="f" * 64,
                    attempt="1",
                    reuse_result_root=root / "source-state",
                    reuse_run_id="source-run",
                )
                ctx = HistoryJobContext(
                    class_payload=class_payload,
                    history=history,
                    scope=DatasetScope(
                        org="eval:rewrite-run:longmemeval",
                        user=history.scope_user,
                    ),
                    sample_id=7,
                    output_dir=output_dir,
                )
                with (
                    patch(
                        "mem_eval.engine.workers.canonical_worker."
                        "resolve_canonical_history_store_reuse",
                        return_value=reuse,
                    ),
                    patch(
                        "mem_eval.engine.workers.canonical_worker.verify_memory_store_allocation",
                        return_value={"redis": 1, "elasticsearch": 1, "milvus": 1},
                    ),
                    patch("mem_eval.engine.workers.canonical_history.EvalHarness") as harness,
                ):
                    run_history_reuse_job(args, ctx)
            harness.assert_not_called()
            build = json.loads(
                (artifact_root / history_build_path(history.history_id)).read_text(encoding="utf-8")
            )
            self.assertEqual(build["build_mode"], "readonly_reuse")
            self.assertEqual(build["allocation"]["memory_store_id"], allocation.memory_store_id)
            self.assertEqual(build["reuse"]["source_run_id"], "source-run")
            metrics = json.loads((output_dir / "add_metrics.json").read_text(encoding="utf-8"))
            self.assertEqual(metrics["status"], "reused")
            self.assertIsNone(metrics["wall_ms"])
            self.assertEqual(metrics["inherited_source"]["history_id"], history.history_id)

    def test_query_usage_separates_rewrite_and_upstream_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api_audit.jsonl"
            rows = [
                {
                    "event": "model_call_attempt",
                    "query_id": "q1",
                    "stage": "query_rewrite",
                    "status": "success",
                    "cache_status": "miss",
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                    "elapsed_ms": 20.0,
                },
                {
                    "event": "model_call_attempt",
                    "query_id": "q1",
                    "stage": "answer",
                    "status": "success",
                    "cache_status": "hit",
                    "usage": {
                        "prompt_tokens": 7,
                        "completion_tokens": 3,
                        "total_tokens": 10,
                    },
                    "elapsed_ms": 2.0,
                },
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

            usage = collect_query_usage(path, "q1")

        self.assertEqual(usage["prompt_tokens"], 17)
        self.assertEqual(usage["completion_tokens"], 8)
        self.assertEqual(usage["total_tokens"], 25)
        self.assertEqual(usage["upstream_total_tokens"], 15)
        self.assertEqual(usage["upstream_requests"], 1)
        self.assertEqual(usage["by_stage"]["query_rewrite"]["total_tokens"], 15)
        self.assertEqual(usage["by_stage"]["query_rewrite"]["latency_ms_sum"], 20.0)
        self.assertEqual(usage["by_stage"]["answer"]["total_tokens"], 10)

    def test_query_job_restores_source_scope_and_locators_for_reuse(self) -> None:
        bundle = make_selection("longmemeval")
        history = bundle.histories[0]
        query = replace(
            bundle.queries[0],
            evaluation=replace(
                bundle.queries[0].evaluation,
                profile_id="longmemeval-cleaned-2025-09",
            ),
        )
        with tempfile.TemporaryDirectory() as directory, jiuwen_search_types():
            root = Path(directory)
            with patch.dict(os.environ, _SOURCE_ENV, clear=False):
                allocation = allocation_from_environment(
                    AllocationEnvironmentSpec(
                        run_id="source-run",
                        sample_id=7,
                        sample_attempt=1,
                        scope=DatasetScope(
                            org="eval:source-run:longmemeval",
                            user=history.scope_user,
                        ),
                        method_fingerprint="a" * 64,
                        purpose="canonical_history_build",
                    )
                )
                args = write_query_job_inputs(
                    root,
                    QueryJobFixtureSpec(
                        source_id="longmemeval",
                        history=history,
                        query=query,
                        sample_id=7,
                        runtime_org="eval:rewrite-run:longmemeval",
                        runtime_user=history.scope_user,
                        build_relpath=history_build_path(history.history_id),
                        build_payload={
                            "schema_version": 3,
                            "history_id": history.history_id,
                            "build_mode": "readonly_reuse",
                            "reuse": {"source_run_id": "source-run"},
                            "allocation": snapshot_value(allocation),
                            "key2ids": {},
                            "key_sessions": {},
                            "persisted_units": [],
                        },
                        run_id="rewrite-run",
                    ),
                )
                outcome = SimpleNamespace(
                    result=SimpleNamespace(items=[]),
                    public_wall_ms=2.0,
                    storage_recall_wall_ms=1.0,
                )
                harness = SimpleNamespace(sut=SimpleNamespace(search=Mock(return_value=outcome)))
                observed_environment: dict[str, str] = {}

                def load_config(_path: str | Path) -> tuple[None, dict[str, object]]:
                    observed_environment.update(
                        {
                            "redis": os.environ["REDIS_URL"],
                            "es": os.environ["ES_FULLTEXT_INDEX"],
                            "milvus": os.environ["MEM_EVAL_MILVUS_COLLECTION"],
                        }
                    )
                    return None, {}

                with (
                    patch(
                        "mem_eval.engine.workers.canonical_worker.EvalHarness",
                        return_value=harness,
                    ),
                    patch(
                        "mem_eval.engine.workers.canonical_worker.load_memory_config",
                        side_effect=load_config,
                    ),
                    patch(
                        "mem_eval.engine.workers.canonical_worker.build_adapters",
                        return_value=(None, None),
                    ),
                    patch("mem_eval.engine.workers.canonical_worker.TaskProtocolRunner") as runner,
                    patch.dict(os.environ, {"ANSWER_JUDGE_MODEL": "GLM-5.2"}, clear=False),
                ):
                    runner.return_value.execute.side_effect = RuntimeError("stop after retrieval")
                    with self.assertRaisesRegex(RuntimeError, "stop after retrieval"):
                        run_query_job(args)

        self.assertEqual(
            observed_environment,
            {
                "redis": "redis://127.0.0.1:6379/5",
                "es": "source_l2",
                "milvus": "source_c2",
            },
        )
        search_context = harness.sut.search.call_args.args[1]
        self.assertEqual(search_context.scope.org, "eval:source-run:longmemeval")
        self.assertEqual(search_context.scope.user, history.scope_user)

    def test_query_job_persists_each_retrieval_before_qa(self) -> None:
        bundle = make_selection("timlmembench_zh")
        history = bundle.histories[0]
        query = replace(
            bundle.queries[0],
            question_time="2026-05-02T23:14:00+08:00",
            evaluation=replace(
                bundle.queries[0].evaluation,
                profile_id="timlmembench-zh-answer-policy-v1",
                qa_prompt_profile_id="daily-zh-grounded-qa-v1",
            ),
        )
        with tempfile.TemporaryDirectory() as directory, jiuwen_search_types():
            root = Path(directory)
            args = write_query_job_inputs(
                root,
                QueryJobFixtureSpec(
                    source_id="timlmembench_zh",
                    history=history,
                    query=query,
                    sample_id=1,
                    runtime_org="eval",
                    runtime_user="h1",
                    build_relpath=history_build_path(history.history_id),
                    build_payload={
                        "history_id": history.history_id,
                        "key2ids": {},
                        "key_sessions": {},
                        "persisted_units": [],
                    },
                    run_id="run-1",
                ),
            )
            outcome = SimpleNamespace(
                result=SimpleNamespace(items=[]),
                public_wall_ms=2.0,
                storage_recall_wall_ms=1.0,
            )
            harness = SimpleNamespace(sut=SimpleNamespace(search=Mock(return_value=outcome)))
            runner = SimpleNamespace(execute=Mock(side_effect=RuntimeError("mock QA failure")))
            with (
                patch(
                    "mem_eval.engine.workers.canonical_worker.EvalHarness",
                    return_value=harness,
                ),
                patch(
                    "mem_eval.engine.workers.canonical_worker.load_memory_config",
                    return_value=(None, {}),
                ),
                patch(
                    "mem_eval.engine.workers.canonical_worker.build_adapters",
                    return_value=(None, None),
                ),
                patch(
                    "mem_eval.engine.workers.canonical_worker.TaskProtocolRunner",
                    return_value=runner,
                ),
                patch.dict(os.environ, {"ANSWER_JUDGE_MODEL": "GLM-5.2"}, clear=False),
                self.assertRaisesRegex(RuntimeError, "mock QA failure"),
            ):
                run_query_job(args)
            search_options = harness.sut.search.call_args.args[2]
            self.assertIsNone(search_options.as_of)
            self.assertEqual(search_options.filters, {"t_message": {"lte": 1777734840000}})
            result = json.loads(
                (Path(args.artifact_root) / query_result_path(query.query_id)).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(result["schema_version"], 4)
            self.assertEqual(set(result["cutoffs"]), {"100"})
            self.assertEqual(
                result["cutoffs"]["100"]["evaluation"]["retrieval_status"],
                "succeeded",
            )
            self.assertEqual(result["cutoffs"]["100"]["evaluation"]["qa_status"], "failed")

    def test_ranked_sessions_align_with_deduplicated_events(self) -> None:
        events, sessions = ranked_event_sessions(
            ["unit-1", "unit-2"],
            {"unit-1": ["event-1"], "unit-2": ["event-1", "event-2"]},
            {"event-1": ["session-1"], "event-2": ["session-2"]},
        )

        self.assertEqual(events, ("event-1", "event-2"))
        self.assertEqual(sessions, (("session-1",), ("session-2",)))

    def test_execute_job_sets_business_audit_path(self) -> None:
        selections = {"source_a": make_selection("source_a")}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = make_launcher(
                experiment_root=root,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                selections=selections,
                reuse_result_root=root / "source-state",
                reuse_run_id="source-run",
            )
            launcher.prepare()
            job = EvaluationJobStore(run_store).claim("run-1", "worker-1", 30)
            self.assertIsNotNone(job)
            if job is None:
                self.fail("expected queued job to be claimed")
            with (
                patch.dict(
                    os.environ,
                    {
                        "CANONICAL_MEMORY_CONFIG": "/tmp/memory.yml",
                        "CANONICAL_SUT_CONFIG": "/tmp/sut.yml",
                        "CANONICAL_EVALUATOR_CONFIG": "/tmp/evaluator.yml",
                    },
                ),
                patch(
                    "mem_eval.engine.launcher.launcher.subprocess.run",
                    return_value=Mock(returncode=0),
                ) as run,
            ):
                # pylint: disable=protected-access
                launcher._execute_job(job)
            audit_path = root / "canonical-worker" / job.kind / job.job_id / "api_audit.jsonl"
            self.assertEqual(
                run.call_args.kwargs["env"]["LME_CLIENT_API_AUDIT_PATH"],
                str(audit_path),
            )
            command = run.call_args.args[0]
            self.assertIn("--sut-config", command)
            self.assertIn("/tmp/sut.yml", command)
            self.assertIn("--evaluator-config", command)
            self.assertIn("/tmp/evaluator.yml", command)
            self.assertIn("--reuse-result-root", command)
            self.assertIn(str((root / "source-state").resolve()), command)
            self.assertIn("--reuse-run-id", command)
            self.assertIn("source-run", command)
            attempt_index = command.index("--attempt")
            self.assertEqual(command[attempt_index + 1], "1")


if __name__ == "__main__":
    unittest.main()
