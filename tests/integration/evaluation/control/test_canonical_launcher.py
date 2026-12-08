import tempfile
import json
import os
from dataclasses import replace
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from template.evaluation.control.canonical_launcher import (
    CanonicalLauncher,
    CanonicalLauncherError,
    CanonicalRunIdentity,
    CANONICAL_CUTOFFS,
    _source_queries,
    canonical_run_identity_from_payload,
    history_build_path,
    query_manifest_sha256,
    query_result_path,
    history_subset,
    selection_digest,
    smoke_selection,
    validate_frozen_selection,
)
from template.evaluation.contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from template.evaluation.contracts.specs import canonical_sha256
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)
from template.evaluation.control.canonical_query_recovery import retry_failed_query
from template.evaluation.control.memory_store_lifecycle import (
    allocation_from_environment,
)
from template.evaluation.storage.artifact_store import ArtifactStore
from template.evaluation.storage.evaluation_jobs import EvaluationJobStore
from template.evaluation.storage.run_store import RunStore
from template.evaluation.sut.observer import snapshot_value
from template.evaluation.scripts.canonical_job_worker import (
    DATELESS_OBSERVATION_DATE,
    _cleanup_failed_job,
    _collect_query_usage,
    _history_job,
    _history_reuse_job,
    _load_memory_config,
    _query_job,
    _ranked_event_sessions,
    _seeds_from_history,
)
from types import SimpleNamespace
from jiuwen_memory.common.type_def import Scope
from template.evaluation.control.jiuwen_config import prepare_jiuwen_arms


def _selection(source_id: str) -> SelectedBenchmarkBundle:
    history_id = f"{source_id}:h1"
    event = HistoryEvent(
        event_id=f"{history_id}:e1",
        turn_id="e1",
        session_id=f"{source_id}:s1",
        role="user",
        content="Ada traveled to the French capital.",
        timestamp="2024-01-01T00:00:00+00:00",
    )
    history = HistoryCase(
        history_id=history_id,
        dataset_id=source_id,
        source_version="source-v1",
        context_profile_id="full",
        scope_org=source_id,
        scope_user=history_id,
        events=(event,),
    )
    query = QueryCase(
        query_id=f"{source_id}:q1",
        history_id=history_id,
        question="Where did Ada travel?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single_fact_recall",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="fixture-v1",
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
            reference_answers=("Paris",),
        ),
        evidence_event_ids=(event.event_id,),
        answer_session_ids=(event.session_id,),
    )
    counts = {"single_fact_recall": 1}
    return SelectedBenchmarkBundle(
        source_id=source_id,
        source_version="source-v1",
        mapping_version="mapping-v1",
        context_profile=ContextProfile("full", "full", None),
        sampling_algorithm_version="query-first-balanced-v2",
        histories=(history,),
        queries=(query,),
        diagnostics=SelectionDiagnostics(
            requested_query_count_by_family=counts,
            eligible_query_count_by_family=counts,
            actual_query_count_by_family=counts,
            candidate_history_count_by_family=counts,
            selected_history_count_by_family=counts,
            selected_history_count=1,
            history_reuse_count=0,
            sampling_algorithm_version="query-first-balanced-v2",
            mapping_version="mapping-v1",
            context_profile_id="full",
            random_tie_break_digest="a" * 64,
        ),
    )


class CanonicalLauncherTests(unittest.TestCase):
    def test_first_native_add_failure_keeps_durable_usage_and_wall_time(self):
        bundle = _selection("longmemeval")
        history = bundle.histories[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history_path = root / "history.json"
            history_path.write_text(json.dumps({
                "source_id": bundle.source_id, "history": snapshot_value(history),
                "runtime_scope": {"org": "eval", "user": "h1"}, "sample_id": 1,
            }))
            job_path = root / "job.json"
            job_path.write_text(json.dumps({"job": {
                "kind": "history_build", "history_id": history.history_id,
            }}))
            args = SimpleNamespace(
                history_artifact=history_path, job_file=job_path,
                artifact_root=root / "artifacts", output_dir=root / "output",
                run_id="failed-add", method_fingerprint="f" * 64, attempt="1",
            )
            client = Mock()
            client.add.side_effect = RuntimeError("provider failed")
            client.status.return_value = SimpleNamespace(observation_watermark=1)
            observed_usage = {"embedding": {"upstream": {
                "attempts": 1, "missing_usage": 1, "total_tokens": 0,
            }}}
            config = SimpleNamespace(spec=SimpleNamespace(kind="mnemotree"))
            module = "template.evaluation.scripts.canonical_job_worker"
            with patch(module + "._load_comparison_configs", return_value=(config, None)), \
                 patch(module + ".build_memory_sut", return_value=client), \
                 patch(module + "._usage_from_sut_observations", return_value=observed_usage):
                client.read_observations.return_value = []
                with self.assertRaisesRegex(RuntimeError, "provider failed"):
                    _history_job(args)
            path = root / "output/add_metrics.json"
            self.assertTrue(path.is_file(), "first failed Add must produce durable cost evidence")
            metrics = json.loads(path.read_text())
            self.assertEqual(metrics["status"], "failed")
            self.assertEqual(metrics["usage"], observed_usage)
            self.assertGreater(metrics["wall_ms"], 0)
            self.assertEqual(metrics["turns"], [])
            client.add.assert_called_once()
            client.read_observations.assert_called_once()

    def test_add_report_includes_failed_history_usage_and_deferred_cost_once(self):
        def usage(tokens, missing=0):
            return {"embedding": {"upstream": {
                "attempts": 1, "retries": 0, "missing_usage": missing,
                "prompt_tokens": tokens, "completion_tokens": 0,
                "total_tokens": tokens,
            }}}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            launcher = CanonicalLauncher.__new__(CanonicalLauncher)
            launcher.experiment_root = root
            launcher.scheduler = Mock()
            launcher.scheduler.jobs.return_value = [
                SimpleNamespace(kind="history_build", job_id="completed", status="succeeded"),
                SimpleNamespace(kind="history_build", job_id="failed", status="failed"),
            ]
            rows = {
                "completed": {
                    "history_id": "h1", "source_id": "longmemeval",
                    "status": "completed", "wall_ms": 30,
                    "turns": [{"wall_ms": 10, "usage": usage(5)}],
                    "usage": usage(12), "deferred_build_usage": usage(7),
                },
                "failed": {
                    "history_id": "h2", "source_id": "longmemeval",
                    "status": "failed", "wall_ms": 20,
                    "turns": [{"wall_ms": 10, "usage": {}}],
                    "usage": usage(3, missing=1),
                },
            }
            for name, row in rows.items():
                path = root / "canonical-worker/history_build" / name / "add_metrics.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(row), encoding="utf-8")
            result = launcher._collect_add_metrics()["longmemeval"]
            counts = result["usage"]["embedding"]["upstream"]
            self.assertEqual(counts["total_tokens"], 15)
            self.assertEqual(counts["missing_usage"], 1)
            self.assertEqual(counts["attempts"], 2)
            self.assertEqual(result["status_counts"], {"failed": 1, "succeeded": 1})

    def test_rewrite_arm_requires_explicit_source_store_reuse(self):
        bundle = _selection("longmemeval")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schema = root / "schema.json"
            schema.write_text(
                '[{"entity_type":"person","dynamic_property":{"fact":{"desc":"A fact"}}}]',
                encoding="utf-8",
            )
            prepare_jiuwen_arms(
                Path("template/evaluation/configs/longmemeval_0804.yml"), schema, root,
            )
            history_path = root / "history.json"
            history_path.write_text(json.dumps({
                "history": snapshot_value(bundle.histories[0]),
                "runtime_scope": {"org": "eval", "user": "h1"},
                "sample_id": 1,
            }), encoding="utf-8")
            job_path = root / "job.json"
            job_path.write_text(json.dumps({"job": {
                "kind": "history_build", "history_id": bundle.histories[0].history_id,
            }}), encoding="utf-8")
            args = SimpleNamespace(
                history_artifact=history_path, job_file=job_path,
                artifact_root=root / "artifacts", output_dir=root / "output",
                memory_config=root / "jiuwen-st-rewrite.yml",
            )
            with patch("template.evaluation.scripts.canonical_job_worker.EvalHarness") as harness:
                with self.assertRaisesRegex(ValueError, "requires --reuse-result-root"):
                    _history_job(args)
                harness.assert_not_called()

    def test_rewrite_history_reuse_never_calls_add_and_uses_source_scope(self):
        bundle = _selection("longmemeval")
        history = bundle.histories[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schema = root / "schema.json"
            schema.write_text(
                '[{"entity_type":"person","dynamic_property":{"fact":{"desc":"A fact"}}}]',
                encoding="utf-8",
            )
            prepare_jiuwen_arms(
                Path("template/evaluation/configs/longmemeval_0804.yml"),
                schema,
                root,
            )
            history_path = root / "history.json"
            history_path.write_text(
                json.dumps(
                    {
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
                ),
                encoding="utf-8",
            )
            job_path = root / "job.json"
            job_path.write_text(
                json.dumps(
                    {
                        "job": {
                            "kind": "history_build",
                            "history_id": history.history_id,
                        }
                    }
                ),
                encoding="utf-8",
            )
            output_dir = root / "output"
            artifact_root = root / "artifacts"
            run_store = RunStore(root / "run-store.sqlite3")
            run_store.register_run(
                "rewrite-run",
                "f" * 64,
                "deployment",
                "1",
                status="running",
            )
            env = {
                "REDIS_URL": "redis://127.0.0.1:6379/5",
                "ES_URL": "http://127.0.0.1:9200",
                "ES_FULLTEXT_INDEX": "source_l2",
                "ES_FULLTEXT_INDEX_L0": "source_l0",
                "ES_FULLTEXT_INDEX_L1": "source_l1",
                "MEM2_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM2_MILVUS_COLLECTION": "source_c2",
                "MEM2_MILVUS_COLLECTION_L0": "source_c0",
                "MEM2_MILVUS_COLLECTION_L1": "source_c1",
                "SUT_COMMIT": "c" * 40,
            }
            with patch.dict(os.environ, env, clear=False):
                allocation = allocation_from_environment(
                    run_id="source-run",
                    sample_id=7,
                    sample_attempt=1,
                    scope=Scope(
                        org="eval:source-run:longmemeval",
                        user=history.scope_user,
                    ),
                    method_fingerprint="a" * 64,
                    purpose="canonical_history_build",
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
                            history.events[0].event_id: [
                                history.events[0].session_id
                            ]
                        },
                        "persisted_units": [{"id": "unit-1", "content": "memory"}],
                        "observer": {},
                        "provenance": {
                            "sut_commit": "c" * 40,
                            "adapter_contract_version": "mem2-sut-v1",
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
                with patch(
                    "template.evaluation.scripts.canonical_job_worker.resolve_canonical_history_store_reuse",
                    return_value=reuse,
                ), patch(
                    "template.evaluation.scripts.canonical_job_worker.verify_memory_store_allocation",
                    return_value={"redis": 1, "elasticsearch": 1, "milvus": 1},
                ), patch(
                    "template.evaluation.scripts.canonical_job_worker.EvalHarness"
                ) as harness:
                    _history_reuse_job(
                        args,
                        class_payload=json.loads(
                            history_path.read_text(encoding="utf-8")
                        ),
                        history=history,
                        sample_id=7,
                        output_dir=output_dir,
                    )
            harness.assert_not_called()
            build = json.loads(
                (
                    artifact_root / history_build_path(history.history_id)
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(build["build_mode"], "readonly_reuse")
            self.assertEqual(
                build["allocation"]["memory_store_id"],
                allocation.memory_store_id,
            )
            self.assertEqual(
                build["reuse"]["source_run_id"],
                "source-run",
            )
            metrics = json.loads(
                (output_dir / "add_metrics.json").read_text(encoding="utf-8")
            )
            self.assertEqual(metrics["status"], "reused")
            self.assertEqual(metrics["wall_ms"], None)
            self.assertEqual(
                metrics["inherited_source"]["history_id"],
                history.history_id,
            )

    def test_canonical_rewrite_false_is_a_boolean_after_environment_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.yml"
            path.write_text(
                'memory_api:\n  globals: {add_infer: true}\n'
                '  query_parser:\n    default:\n      target: simple\n'
                '      params: {rewrite_enabled: "${QUERY_REWRITE_ENABLED:-false}"}\n',
                encoding="utf-8",
            )
            for value in ("false", "true"):
                with self.subTest(value=value), patch.dict(
                    os.environ, {"QUERY_REWRITE_ENABLED": value}
                ):
                    _, payload = _load_memory_config(path)
                    self.assertIs(
                        payload["query_parser"]["default"]["params"]["rewrite_enabled"],
                        value == "true",
                    )

    def test_query_usage_separates_rewrite_and_upstream_tokens(self):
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
            path.write_text(
                "".join(json.dumps(row) + "\n" for row in rows),
                encoding="utf-8",
            )

            usage = _collect_query_usage(path, "q1")

        self.assertEqual(usage["prompt_tokens"], 17)
        self.assertEqual(usage["completion_tokens"], 8)
        self.assertEqual(usage["total_tokens"], 25)
        self.assertEqual(usage["upstream_total_tokens"], 15)
        self.assertEqual(usage["upstream_requests"], 1)
        self.assertEqual(
            usage["by_stage"]["query_rewrite"]["total_tokens"], 15
        )
        self.assertEqual(
            usage["by_stage"]["query_rewrite"]["latency_ms_sum"], 20.0
        )
        self.assertEqual(usage["by_stage"]["answer"]["total_tokens"], 10)

    def test_query_job_restores_source_scope_and_locators_for_reuse(self):
        bundle = _selection("longmemeval")
        history = bundle.histories[0]
        query = replace(
            bundle.queries[0],
            evaluation=replace(
                bundle.queries[0].evaluation,
                profile_id="longmemeval-cleaned-2025-09",
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history_path = root / "history.json"
            query_path = root / "query.json"
            job_path = root / "job.json"
            history_path.write_text(
                json.dumps(
                    {
                        "sample_id": 7,
                        "runtime_scope": {
                            "org": "eval:rewrite-run:longmemeval",
                            "user": history.scope_user,
                        },
                        "history": snapshot_value(history),
                    }
                ),
                encoding="utf-8",
            )
            query_path.write_text(
                json.dumps(
                    {
                        "source_id": "longmemeval",
                        "context_profile_id": "full",
                        "query": snapshot_value(query),
                    }
                ),
                encoding="utf-8",
            )
            job_path.write_text(
                json.dumps(
                    {
                        "job": {
                            "kind": "query_eval",
                            "history_id": history.history_id,
                            "query_id": query.query_id,
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "REDIS_URL": "redis://127.0.0.1:6379/5",
                "ES_URL": "http://127.0.0.1:9200",
                "ES_FULLTEXT_INDEX": "source_l2",
                "ES_FULLTEXT_INDEX_L0": "source_l0",
                "ES_FULLTEXT_INDEX_L1": "source_l1",
                "MEM2_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM2_MILVUS_COLLECTION": "source_c2",
                "MEM2_MILVUS_COLLECTION_L0": "source_c0",
                "MEM2_MILVUS_COLLECTION_L1": "source_c1",
                "SUT_COMMIT": "c" * 40,
            }
            with patch.dict(os.environ, env, clear=False):
                allocation = allocation_from_environment(
                    run_id="source-run",
                    sample_id=7,
                    sample_attempt=1,
                    scope=Scope(
                        org="eval:source-run:longmemeval",
                        user=history.scope_user,
                    ),
                    method_fingerprint="a" * 64,
                    purpose="canonical_history_build",
                )
                artifact_root = root / "artifacts"
                build_path = (
                    artifact_root / history_build_path(history.history_id)
                )
                build_path.parent.mkdir(parents=True)
                build_path.write_text(
                    json.dumps(
                        {
                            "schema_version": 3,
                            "history_id": history.history_id,
                            "build_mode": "readonly_reuse",
                            "reuse": {"source_run_id": "source-run"},
                            "allocation": snapshot_value(allocation),
                            "key2ids": {},
                            "key_sessions": {},
                            "persisted_units": [],
                        }
                    ),
                    encoding="utf-8",
                )
                sut_config_path = root / "sut.yml"
                sut_config_path.write_text(
                    "schema_version: 1\n"
                    "sut:\n"
                    "  kind: jiuwen\n"
                    "  repository: fixture\n"
                    "  commit: " + "a" * 40 + "\n"
                    "  adapter_contract: mem2-sut-v1\n"
                    "  semantic_config_sha256: " + "b" * 64 + "\n"
                    "runtime:\n"
                    "  transport: http\n"
                    "  base_url: http://127.0.0.1:1\n"
                    "  token_env: MEM2_SUT_TOKEN\n"
                    "  timeout_seconds: 1\n",
                    encoding="utf-8",
                )
                args = SimpleNamespace(
                    history_artifact=str(history_path),
                    query_artifact=str(query_path),
                    artifact_root=str(artifact_root),
                    output_dir=str(root / "output"),
                    job_file=str(job_path),
                    memory_config=str(root / "memory.yml"),
                    sut_config=str(sut_config_path),
                    evaluator_config=str(
                        Path(
                            "template/evaluation/configs/evaluator.comparison.yml"
                        ).resolve()
                    ),
                    run_id="rewrite-run",
                    method_fingerprint="a" * 64,
                    attempt="1",
                )
                outcome = SimpleNamespace(
                    result=SimpleNamespace(items=[]),
                    public_wall_ms=2.0,
                    storage_recall_wall_ms=1.0,
                )
                harness = SimpleNamespace(
                    sut=SimpleNamespace(search=Mock(return_value=outcome))
                )
                observed_environment = {}

                def load_config(_path):
                    observed_environment.update(
                        {
                            "redis": os.environ["REDIS_URL"],
                            "es": os.environ["ES_FULLTEXT_INDEX"],
                            "milvus": os.environ["MEM2_MILVUS_COLLECTION"],
                        }
                    )
                    return None, {}

                with patch(
                    "template.evaluation.scripts.canonical_job_worker.EvalHarness",
                    return_value=harness,
                ), patch(
                    "template.evaluation.scripts.canonical_job_worker._load_memory_config",
                    side_effect=load_config,
                ), patch(
                    "template.evaluation.scripts.canonical_job_worker._build_adapters",
                    return_value=(None, None),
                ), patch(
                    "template.evaluation.scripts.canonical_job_worker.TaskProtocolRunner"
                ) as runner, patch.dict(
                    os.environ,
                    {"ANSWER_JUDGE_MODEL": "GLM-5.2"},
                    clear=False,
                ):
                    runner.return_value.execute.side_effect = RuntimeError(
                        "stop after retrieval"
                    )
                    with self.assertRaisesRegex(
                        RuntimeError, "stop after retrieval"
                    ):
                        _query_job(args)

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

    def test_query_job_persists_each_retrieval_before_qa(self):
        bundle = _selection("timlmembench_zh")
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
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history_path = root / "history.json"
            query_path = root / "query.json"
            job_path = root / "job.json"
            history_path.write_text(
                json.dumps(
                    {
                        "sample_id": 1,
                        "runtime_scope": {"org": "eval", "user": "h1"},
                        "history": snapshot_value(history),
                    }
                ),
                encoding="utf-8",
            )
            query_path.write_text(
                json.dumps(
                    {
                        "source_id": "timlmembench_zh",
                        "context_profile_id": "full",
                        "query": snapshot_value(query),
                    }
                ),
                encoding="utf-8",
            )
            job_path.write_text(
                json.dumps(
                    {
                        "job": {
                            "kind": "query_eval",
                            "history_id": history.history_id,
                            "query_id": query.query_id,
                        }
                    }
                ),
                encoding="utf-8",
            )
            artifact_root = root / "artifacts"
            build_path = artifact_root / history_build_path(history.history_id)
            build_path.parent.mkdir(parents=True)
            build_path.write_text(
                json.dumps(
                    {
                        "history_id": history.history_id,
                        "key2ids": {},
                        "key_sessions": {},
                        "persisted_units": [],
                    }
                ),
                encoding="utf-8",
            )
            sut_config_path = root / "sut.yml"
            sut_config_path.write_text(
                "schema_version: 1\n"
                "sut:\n"
                "  kind: jiuwen\n"
                "  repository: fixture\n"
                "  commit: " + "a" * 40 + "\n"
                "  adapter_contract: mem2-sut-v1\n"
                "  semantic_config_sha256: " + "b" * 64 + "\n"
                "runtime:\n"
                "  transport: http\n"
                "  base_url: http://127.0.0.1:1\n"
                "  token_env: MEM2_SUT_TOKEN\n"
                "  timeout_seconds: 1\n",
                encoding="utf-8",
            )
            args = SimpleNamespace(
                history_artifact=str(history_path),
                query_artifact=str(query_path),
                artifact_root=str(artifact_root),
                output_dir=str(root / "output"),
                job_file=str(job_path),
                memory_config=str(root / "memory.yml"),
                sut_config=str(sut_config_path),
                evaluator_config=str(
                    Path(
                        "template/evaluation/configs/evaluator.comparison.yml"
                    ).resolve()
                ),
                run_id="run-1",
                method_fingerprint="a" * 64,
                attempt="1",
            )
            outcome = SimpleNamespace(
                result=SimpleNamespace(items=[]),
                public_wall_ms=2.0,
                storage_recall_wall_ms=1.0,
            )
            harness = SimpleNamespace(
                sut=SimpleNamespace(search=Mock(return_value=outcome))
            )
            judge = SimpleNamespace(
                score=1.0,
                passed=True,
                primary_metric_name="qa_accuracy",
                primary_metric_value=1.0,
                metadata={},
            )
            success = SimpleNamespace(
                protocol_id="longmemeval.cleaned-2025-09.v2",
                binding={"qa_prompt_profile_id": "daily-native-v1"},
                judge=judge,
                cache_status="miss",
                prompt_tokens=10,
                completion_tokens=2,
                upstream_requests=2,
                answer_latency_ms=3.0,
                judge_latency_ms=4.0,
                answer={"answer": "Paris"},
                answer_raw="Paris",
                judge_outputs=("yes",),
            )
            runner = SimpleNamespace(
                execute=Mock(side_effect=RuntimeError("mock QA failure"))
            )
            with patch(
                "template.evaluation.scripts.canonical_job_worker.EvalHarness",
                return_value=harness,
            ), patch(
                "template.evaluation.scripts.canonical_job_worker._load_memory_config",
                return_value=(None, {}),
            ), patch(
                "template.evaluation.scripts.canonical_job_worker._build_adapters",
                return_value=(None, None),
            ), patch(
                "template.evaluation.scripts.canonical_job_worker.TaskProtocolRunner",
                return_value=runner,
            ), patch.dict(
                os.environ,
                {"ANSWER_JUDGE_MODEL": "GLM-5.2"},
                clear=False,
            ):
                with self.assertRaisesRegex(RuntimeError, "mock QA failure"):
                    _query_job(args)
            search_params = harness.sut.search.call_args.kwargs
            self.assertIsNone(search_params["as_of"])
            self.assertEqual(search_params["filters"], {"t_message": {"lte": 1777734840000}})
            result = json.loads(
                (artifact_root / query_result_path(query.query_id)).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(result["schema_version"], 4)
            self.assertEqual(set(result["cutoffs"]), {"100"})
            self.assertEqual(
                result["cutoffs"]["100"]["evaluation"]["retrieval_status"],
                "succeeded",
            )
            self.assertEqual(
                result["cutoffs"]["100"]["evaluation"]["qa_status"],
                "failed",
            )

    def test_identity_binds_method_fingerprint_to_selection_manifest(self):
        payload = {
            "method_fingerprint": "b" * 64,
            "runtime_deployment_id": "deployment-1",
            "method_manifest": {
                "protocol": {
                    "parameters": {
                        "sample_selection_sha256": "c" * 64,
                    }
                }
            },
        }
        identity = canonical_run_identity_from_payload(
            payload,
            run_id="run-1",
            attempt_id="1",
            selection_manifest_sha256="c" * 64,
        )
        self.assertEqual(identity.method_fingerprint, "b" * 64)
        with self.assertRaisesRegex(
            CanonicalLauncherError,
            "selection does not match",
        ):
            canonical_run_identity_from_payload(
                payload,
                run_id="run-1",
                attempt_id="1",
                selection_manifest_sha256="d" * 64,
            )

    def test_query_manifest_uses_source_then_query_id_order(self):
        source_a = _selection("source_a")
        source_b = _selection("source_b")
        first = source_b.queries[0]
        second = replace(first, query_id="source_b:q2")
        source_b = replace(source_b, queries=(second, first))

        rows = _source_queries({"source_b": source_b, "source_a": source_a})

        self.assertEqual(
            [(row["source_id"], row["query_id"]) for row in rows],
            [
                ("source_a", "source_a:q1"),
                ("source_b", "source_b:q1"),
                ("source_b", "source_b:q2"),
            ],
        )

    def test_smoke_selection_keeps_one_evidence_turn_and_query(self):
        source = _selection("source_a")
        history = source.histories[0]
        noise = replace(
            history.events[0],
            event_id="source_a:h1:e2",
            turn_id="e2",
            content="Ada also likes tea.",
        )
        source = replace(
            source,
            histories=(replace(history, events=(noise, history.events[0])),),
        )

        selected = smoke_selection(
            {"source_a": source},
            source_id="source_a",
            history_events=1,
            queries=1,
        )

        self.assertEqual(len(selected["source_a"].histories), 1)
        self.assertEqual(
            selected["source_a"].histories[0].events[0].event_id,
            "source_a:h1:e1",
        )
        self.assertEqual(len(selected["source_a"].queries), 1)

    def test_job_store_names_are_isolated_by_run(self):
        first = CanonicalLauncher._job_environment(
            run_id="run-a", history_id="history-1", sample_id=0, attempt=1
        )
        second = CanonicalLauncher._job_environment(
            run_id="run-b", history_id="history-1", sample_id=0, attempt=1
        )

        self.assertNotEqual(
            first["ES_FULLTEXT_INDEX"], second["ES_FULLTEXT_INDEX"]
        )
        self.assertNotEqual(
            first["MEM2_MILVUS_COLLECTION"], second["MEM2_MILVUS_COLLECTION"]
        )

    def test_history_seed_enables_infer_for_every_turn(self):
        payload = {
            "history": {
                "history_id": "history-1",
                "dataset_id": "source_a",
                "source_version": "source-v1",
                "context_profile_id": "full",
                "scope_org": "source_a",
                "scope_user": "history-1",
                "events": [
                    {
                        "event_id": "event-1",
                        "turn_id": "turn-1",
                        "session_id": "session-1",
                        "role": "user",
                        "content": "Paris is the capital of France.",
                        "metadata": {"infer": True, "procedural": True, "middle": True},
                    }
                ],
                "metadata": {},
            },
            "queries": [],
        }
        seeds = _seeds_from_history(
            payload, Scope(org="run", user="history-1"), infer=True
        )

        self.assertIs(seeds[0].metadata["infer"], True)
        self.assertNotIn("retain_source", seeds[0].metadata)

        raw_seeds = _seeds_from_history(
            payload, Scope(org="run", user="history-1"), infer=False
        )
        self.assertIs(raw_seeds[0].metadata["infer"], False)
        self.assertNotIn("procedural", raw_seeds[0].metadata)
        self.assertNotIn("middle", raw_seeds[0].metadata)
        self.assertEqual(raw_seeds[0].content, seeds[0].content)
        self.assertEqual(seeds[0].metadata["observation_date"], DATELESS_OBSERVATION_DATE)

    def test_seeds_from_history_normalizes_timestamps_and_freezes_observation_date(self):
        payload = {
            "history": {
                "history_id": "history-dates",
                "dataset_id": "multi",
                "source_version": "multi-v1",
                "context_profile_id": "full",
                "scope_org": "multi",
                "scope_user": "history-dates",
                "events": [
                    {
                        "event_id": "e-beam",
                        "turn_id": "t1",
                        "session_id": "s1",
                        "role": "user",
                        "content": "beam event",
                        "timestamp": "March-03-2024",
                        "metadata": {},
                    },
                    {
                        "event_id": "e-naive",
                        "turn_id": "t2",
                        "session_id": "s1",
                        "role": "user",
                        "content": "halumem/locomo naive iso",
                        "timestamp": "2025-09-04T06:02:20",
                        "metadata": {},
                    },
                    {
                        "event_id": "e-aware",
                        "turn_id": "t3",
                        "session_id": "s1",
                        "role": "user",
                        "content": "timlmembench aware iso",
                        "timestamp": "2025-05-08T10:12:00+08:00",
                        "metadata": {},
                    },
                    {
                        "event_id": "e-explicit",
                        "turn_id": "t4",
                        "session_id": "s1",
                        "role": "user",
                        "content": "longmemeval explicit obs_date",
                        "timestamp": "2023-06-07T14:20:00",
                        "metadata": {"observation_date": "2023-06-06"},
                    },
                    {
                        "event_id": "e-dateless",
                        "turn_id": "t5",
                        "session_id": "s1",
                        "role": "user",
                        "content": "personamem/perltqa dateless",
                        "timestamp": None,
                        "metadata": {},
                    },
                ],
                "metadata": {},
            },
            "queries": [],
        }
        seeds = {
            s.key: s
            for s in _seeds_from_history(
                payload, Scope(org="run", user="history-dates"), infer=True
            )
        }

        self.assertIsNotNone(seeds["e-beam"].occurred_at)
        self.assertIsNotNone(seeds["e-beam"].occurred_at.utcoffset())
        self.assertEqual(seeds["e-beam"].metadata["observation_date"], "2024-03-03")

        self.assertIsNotNone(seeds["e-naive"].occurred_at)
        self.assertIsNotNone(seeds["e-naive"].occurred_at.utcoffset())
        self.assertEqual(seeds["e-naive"].metadata["observation_date"], "2025-09-04")

        self.assertIsNotNone(seeds["e-aware"].occurred_at)
        self.assertEqual(
            seeds["e-aware"].occurred_at.utcoffset().total_seconds(), 8 * 3600
        )
        self.assertEqual(seeds["e-aware"].metadata["observation_date"], "2025-05-08")

        self.assertIsNotNone(seeds["e-explicit"].occurred_at)
        self.assertIsNotNone(seeds["e-explicit"].occurred_at.utcoffset())
        self.assertEqual(seeds["e-explicit"].metadata["observation_date"], "2023-06-06")

        self.assertIsNone(seeds["e-dateless"].occurred_at)
        self.assertEqual(
            seeds["e-dateless"].metadata["observation_date"],
            DATELESS_OBSERVATION_DATE,
        )

    def test_ranked_sessions_align_with_deduplicated_events(self):
        events, sessions = _ranked_event_sessions(
            ["unit-1", "unit-2"],
            {"unit-1": ["event-1"], "unit-2": ["event-1", "event-2"]},
            {"event-1": ["session-1"], "event-2": ["session-2"]},
        )

        self.assertEqual(events, ("event-1", "event-2"))
        self.assertEqual(sessions, (("session-1",), ("session-2",)))

    def test_prepare_enqueues_history_and_query_jobs_idempotently(self):
        selections = {
            "source_a": _selection("source_a"),
            "source_b": _selection("source_b"),
        }

        manifest = {
            "selection_key": "full-fixture-v1",
            "selection_digest": selection_digest(selections),
            "query_manifest_sha256": query_manifest_sha256(selections),
            "sources": {
                source_id: {
                    "bundle_sha256": canonical_sha256(bundle),
                    "history_count": len(bundle.histories),
                    "query_count": len(bundle.queries),
                }
                for source_id, bundle in selections.items()
            },
        }
        validate_frozen_selection(selections, manifest)
        identity = CanonicalRunIdentity(
            run_id="run-1",
            attempt_id="1",
            method_fingerprint="b" * 64,
            deployment_id="deployment-1",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = CanonicalLauncher(
                identity=identity,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                experiment_root=root,
                selections=selections,
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("python", "worker.py"),
                workers=2,
                lease_seconds=30,
            )

            first = launcher.prepare()
            second = launcher.prepare()

            self.assertEqual(first.enqueued, 4)
            self.assertEqual(second.enqueued, 0)
            snapshot = EvaluationJobStore(run_store).snapshot("run-1")
            self.assertEqual(snapshot.queued, 4)
            self.assertEqual(snapshot.running, 0)
            self.assertTrue((root / "artifacts/canonical/selection.json").is_file())
            selection_payload = json.loads(
                (root / "artifacts/canonical/selection.json").read_text(
                    encoding="utf-8"
                )
            )
            for source_id in selections:
                self.assertEqual(
                    selection_payload["source_summaries"][source_id][
                        "qa_prompt_profile_ids"
                    ],
                    [DAILY_NATIVE_PROFILE_ID],
                )
            for bundle in selections.values():
                history = bundle.histories[0]
                history_path = first.artifacts.history_paths[history.history_id]
                self.assertTrue((root / "artifacts" / history_path).is_file())
                query = bundle.queries[0]
                query_payload = json.loads(
                    (
                        root / "artifacts" / first.artifacts.query_paths[query.query_id]
                    ).read_text(encoding="utf-8")
                )
                self.assertEqual(
                    query_payload["query"]["evaluation"]["qa_prompt_profile_id"],
                    DAILY_NATIVE_PROFILE_ID,
                )
                self.assertTrue(history_build_path(history.history_id).startswith("canonical/"))

    def test_execute_job_sets_business_audit_path(self):
        selections = {"source_a": _selection("source_a")}
        identity = CanonicalRunIdentity(
            run_id="run-1",
            attempt_id="1",
            method_fingerprint="b" * 64,
            deployment_id="deployment-1",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = CanonicalLauncher(
                identity=identity,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                experiment_root=root,
                selections=selections,
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("python", "worker.py"),
                workers=1,
                lease_seconds=30,
                reuse_result_root=root / "source-state",
                reuse_run_id="source-run",
            )
            launcher.prepare()
            job = EvaluationJobStore(run_store).claim("run-1", "worker-1", 30)
            assert job is not None
            with patch.dict(
                os.environ,
                {
                    "CANONICAL_MEMORY_CONFIG": "/tmp/memory.yml",
                    "CANONICAL_SUT_CONFIG": "/tmp/sut.yml",
                    "CANONICAL_EVALUATOR_CONFIG": "/tmp/evaluator.yml",
                },
            ), patch(
                "template.evaluation.control.canonical_launcher.subprocess.run",
                return_value=Mock(returncode=0),
            ) as run:
                launcher._execute_job(job)
            audit_path = (
                root
                / "canonical-worker"
                / job.kind
                / job.job_id
                / "api_audit.jsonl"
            )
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

    def test_retried_job_uses_claim_epoch_as_attempt(self):
        selections = {"source_a": _selection("source_a")}
        identity = CanonicalRunIdentity(
            run_id="run-1",
            attempt_id="1",
            method_fingerprint="b" * 64,
            deployment_id="deployment-1",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = CanonicalLauncher(
                identity=identity,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                experiment_root=root,
                selections=selections,
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("python", "worker.py"),
                workers=1,
                lease_seconds=30,
            )
            launcher.prepare()
            jobs = EvaluationJobStore(run_store)
            first = jobs.claim("run-1", "worker-1", 30)
            assert first is not None
            jobs.finish(first, "failed")
            jobs.requeue_failed_history("run-1", first.history_id)
            retried = jobs.claim("run-1", "worker-2", 30)
            assert retried is not None
            with patch.dict(
                os.environ,
                {
                    "CANONICAL_MEMORY_CONFIG": "/tmp/memory.yml",
                    "CANONICAL_SUT_CONFIG": "/tmp/sut.yml",
                    "CANONICAL_EVALUATOR_CONFIG": "/tmp/evaluator.yml",
                },
            ), patch(
                "template.evaluation.control.canonical_launcher.subprocess.run",
                return_value=Mock(returncode=0),
            ) as run:
                launcher._execute_job(retried)
            command = run.call_args.args[0]
            attempt_index = command.index("--attempt")
            self.assertEqual(retried.lease_epoch, 3)
            self.assertEqual(command[attempt_index + 1], "3")

    def test_history_subset_preserves_only_requested_histories_and_queries(self):
        selections = {
            "source_a": _selection("source_a"),
            "source_b": _selection("source_b"),
        }
        subset = history_subset(selections, ("source_b:h1",))
        self.assertEqual(tuple(subset), ("source_b",))
        self.assertEqual(
            [history.history_id for history in subset["source_b"].histories],
            ["source_b:h1"],
        )
        self.assertEqual(
            [query.query_id for query in subset["source_b"].queries],
            ["source_b:q1"],
        )
        self.assertEqual(
            subset["source_b"].diagnostics.actual_query_count_by_family,
            {"single_fact_recall": 1},
        )
        with self.assertRaisesRegex(
            CanonicalLauncherError, "history is not selected"
        ):
            history_subset(selections, ("missing",))

    def test_retry_resumes_only_failed_query_and_republishes_report(self):
        bundle = _selection("source_a")
        query = bundle.queries[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "runtime/run_store.sqlite3"
            store = RunStore(database)
            artifacts = ArtifactStore(root / "artifacts")
            options = dict(
                identity=CanonicalRunIdentity("run-1", "1", "b" * 64, "deployment-1"),
                run_store=store,
                artifact_store=artifacts,
                experiment_root=root,
                selections={"source_a": bundle},
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("python", "worker.py"),
                workers=1,
                lease_seconds=30,
            )
            launcher = CanonicalLauncher(**options)
            launcher.prepare()
            history_job = launcher.job_store.claim("run-1", "test", 30)
            launcher.job_store.finish(history_job, "succeeded")
            artifacts.put_json(history_build_path(query.history_id), {
                "history_id": query.history_id, "source_id": "source_a",
            })

            def fail_once(job):
                output = root / "canonical-worker/query_eval" / job.job_id
                output.mkdir(parents=True)
                (output / "outcome.json").write_text(json.dumps({
                    "status": "failed", "failure_class": "ModelCallError",
                }))
                (output / "worker.log").write_text("first execution failed\n")
                (output / "api_audit.jsonl").write_text(json.dumps({
                    "event": "model_call_attempt", "stage": "answer",
                    "query_id": query.query_id, "status": "error",
                    "http_status": 429, "failure_class": "rate_limited",
                }) + "\n")
                return "failed"

            with patch.object(launcher, "_execute_job", side_effect=fail_once):
                self.assertFalse(launcher.run().complete)
            retry_failed_query(
                experiment_root=root, artifact_root=artifacts.root,
                run_store_path=database, run_id="run-1", query_id=query.query_id,
                apply=True,
            )
            resumed = CanonicalLauncher(**options)

            def succeed(job):
                self.assertEqual((job.kind, job.query_id), ("query_eval", query.query_id))
                artifacts.put_json(query_result_path(query.query_id), {
                    "schema_version": 4,
                    "cutoffs": {str(k): {"evaluation": {
                        "query_id": query.query_id, "source_id": "source_a",
                        "history_id": query.history_id,
                        "canonical_family": query.canonical_family.value,
                        "raw_family": query.raw_family, "protocol_id": "fixture-v1",
                        "context_profile_id": "full", "feature_arm": "TS",
                        "top_k": k, "status": "succeeded",
                        "retrieval_status": "succeeded",
                        "qa_status": "succeeded",
                        "usage_observed": True,
                        "judge_passed": True,
                        "primary_metric_name": "qa_accuracy", "primary_metric_value": 1.0,
                    }} for k in CANONICAL_CUTOFFS}
                })
                return "succeeded"

            with patch.object(resumed, "_execute_job", side_effect=succeed) as execute:
                self.assertTrue(resumed.run().complete)
            execute.assert_called_once()
            self.assertTrue((root / "EXPERIMENT_COMPLETE").exists())
            self.assertFalse((root / "EXPERIMENT_FAILED").exists())
            self.assertEqual(len(list((root / "runtime/retry-history").glob("*/report.json"))), 1)
            self.assertEqual(store.get_run("run-1").status, "completed")

    def test_failed_history_job_cleans_allocated_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = root / "history.json"
            history.write_text(json.dumps({"sample_id": 7}), encoding="utf-8")
            args = SimpleNamespace(
                kind="history_build",
                history_artifact=str(history),
                run_store=str(root / "runtime/run_store.sqlite3"),
                artifact_root=str(root / "artifacts"),
                run_id="run-1",
                attempt="1",
            )
            lifecycle = Mock()
            lifecycle.cleanup_failed_attempt.return_value = (
                {"memory_store_id": "store-1", "ok": True},
            )
            with patch(
                "template.evaluation.scripts.canonical_job_worker.MemoryStoreLifecycle",
                return_value=lifecycle,
            ):
                result = _cleanup_failed_job(
                    args,
                    outcome_status="failed",
                    failure_class="ModelCallError",
                )
            self.assertTrue(result["attempted"])
            self.assertEqual(
                result["results"],
                [{"memory_store_id": "store-1", "ok": True}],
            )
            self.assertEqual(
                lifecycle.cleanup_failed_attempt.call_args.kwargs["sample_id"],
                7,
            )

    def test_frozen_selection_mismatch_fails_closed(self):
        selections = {"source_a": _selection("source_a")}
        with self.assertRaises(CanonicalLauncherError):
            validate_frozen_selection(
                selections,
                {
                    "selection_key": "daily-v1",
                    "selection_digest": "0" * 64,
                    "query_manifest_sha256": query_manifest_sha256(selections),
                    "sources": {},
                },
            )

    def test_comparison_cutoffs_follow_frozen_evaluator_config(self):
        with patch.dict(
            os.environ,
            {
                "CANONICAL_EVALUATOR_CONFIG": str(
                    Path("template/evaluation/configs/evaluator.comparison.yml").resolve()
                )
            },
            clear=False,
        ):
            self.assertEqual(CanonicalLauncher._comparison_cutoffs(), (100,))

    def test_settled_history_releases_milvus_collections_once_and_skips_reuse(self):
        from template.evaluation.control.canonical_launcher import _MilvusCollectionReleaser

        class _FakeMilvusClient:
            def __init__(self, uri: str) -> None:
                self.uri = uri
                self.existing: set[str] = set()
                self.released: list[str] = []
                self.closed = False

            def has_collection(self, *, collection_name: str) -> bool:
                return collection_name in self.existing

            def release_collection(self, *, collection_name: str) -> None:
                self.released.append(collection_name)

            def close(self) -> None:
                self.closed = True

        clients: dict[str, _FakeMilvusClient] = {}

        def factory(uri: str) -> _FakeMilvusClient:
            c = _FakeMilvusClient(uri)
            clients[uri] = c
            return c

        bundle = _selection("longmemeval")
        history = bundle.histories[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "run_store.sqlite3")
            artifact_store = ArtifactStore(root / "artifacts")
            identity = CanonicalRunIdentity(
                run_id="run-release-test",
                attempt_id=1,
                method_fingerprint="a" * 64,
                deployment_id="b" * 64,
            )
            launcher = CanonicalLauncher(
                identity=identity,
                run_store=run_store,
                artifact_store=artifact_store,
                experiment_root=root / "exp",
                selections={"longmemeval": bundle},
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("true",),
                workers=1,
                lease_seconds=30.0,
                poll_seconds=0.05,
                milvus_client_factory=factory,
            )
            launcher.prepare()
            with patch.dict(
                os.environ,
                {
                    "MILVUS_LOW": "http://127.0.0.1:19530",
                    "MILVUS_HIGH": "http://127.0.0.1:19530",
                    "ES_HOSTS": "http://127.0.0.1:9200",
                },
                clear=False,
            ):
                env = launcher._job_environment(
                    run_id=identity.run_id,
                    history_id=history.history_id,
                    sample_id=launcher.artifacts.history_sample_ids[history.history_id],
                    attempt=1,
                )
                l2_col = env["MEM2_MILVUS_COLLECTION"]

                # Not settled while history_build is queued/running or queries remain queued.
                self.assertFalse(launcher.scheduler.is_history_settled(history.history_id))
                hb = launcher.scheduler.claim("w1", lease_seconds=30.0)
                assert hb is not None and hb.kind == "history_build"
                launcher.scheduler.finish(hb, status="succeeded")
                self.assertFalse(launcher.scheduler.is_history_settled(history.history_id))
                launcher._maybe_release_settled_history(hb, "succeeded")
                self.assertEqual(clients, {})

                # Complete all query_eval jobs for this history.
                last_q = None
                while True:
                    qj = launcher.scheduler.claim("w1", lease_seconds=30.0)
                    if qj is None:
                        break
                    last_q = qj
                    launcher.scheduler.finish(qj, status="succeeded")
                assert last_q is not None
                self.assertTrue(launcher.scheduler.is_history_settled(history.history_id))

                # Pre-populate client with only l2 existing (l0/l1 absent).
                def seeded_factory(uri: str) -> _FakeMilvusClient:
                    c = factory(uri)
                    c.existing.add(l2_col)
                    return c

                launcher._milvus_releaser = _MilvusCollectionReleaser(seeded_factory)
                launcher._maybe_release_settled_history(last_q, "succeeded")
                # Calling twice is idempotent (released once only).
                launcher._maybe_release_settled_history(last_q, "succeeded")
                self.assertEqual(clients["http://127.0.0.1:19530"].released, [l2_col])
                launcher._milvus_releaser.close()
                self.assertTrue(clients["http://127.0.0.1:19530"].closed)

                # Readonly reuse must never release the source run's collections.
                reuse_clients: list[str] = []
                launcher.reuse_result_root = str(root / "source")
                launcher._released_histories.clear()
                launcher._milvus_releaser = _MilvusCollectionReleaser(
                    lambda uri: reuse_clients.append(uri) or _FakeMilvusClient(uri)
                )
                launcher._maybe_release_settled_history(last_q, "succeeded")
                self.assertEqual(reuse_clients, [])


if __name__ == "__main__":
    unittest.main()
