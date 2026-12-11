from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from mem_eval.common.contracts.dataset_types import (
    CaseOutcome,
    Dataset,
    MemorySeed,
)
from mem_eval.common.contracts.dataset_types import (
    DatasetQueryCase as QueryCase,
)
from mem_eval.common.contracts.dataset_types import (
    DatasetScope as Scope,
)
from mem_eval.engine.finalize.finalize import (
    build_attempt_manifest,
    check_attempt_health,
    validate_sample_attempt,
)
from mem_eval.engine.run_status import (
    accept_completed_sample,
    verify_completed_run,
)
from mem_eval.engine.sample_pipeline import SamplePipeline
from mem_eval.engine.workers.e2e_runner import (
    _build_judge,
    _evaluation_protocol,
)
from mem_eval.metrics.run_summary import summarize_run
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval_gateway.config import load_llm_config
from mem_eval_gateway.llm_gateway import LLMGatewayRuntime, create_server

pytestmark = pytest.mark.e2e


MODEL = "simulated-longmemeval-model"
LOCAL_TOKEN = "mem-eval-extract"
RUN_ID = "run-formal-chain"


def _chat_response(content: str) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {"content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 20,
            "completion_tokens": 5,
            "total_tokens": 25,
        },
    }


class _SequenceUpstream:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = responses
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/v1/chat/completions"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def _handler(self):
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
                _ = (self, format, args)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                upstream.requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": self.rfile.read(length),
                    }
                )
                index = min(len(upstream.requests) - 1, len(upstream.responses) - 1)
                body = json.dumps(upstream.responses[index]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler


class _Redis:
    @staticmethod
    def scan_iter(match, count):
        _ = count
        return iter([f"{match.rstrip('*')}memory"])

    @staticmethod
    def memory_usage(key):
        _ = key
        return 10


class _Indices:
    @staticmethod
    def stats(index):
        _ = index
        return {
            "_all": {
                "total": {
                    "docs": {"count": 1},
                    "store": {"size_in_bytes": 20},
                }
            }
        }


class _Milvus:
    @staticmethod
    def get_collection_stats(collection_name):
        _ = collection_name
        return {"row_count": 1}


@contextmanager
def _backend_factory(allocation):
    yield SimpleNamespace(
        redis_client=_Redis(),
        elasticsearch_client=SimpleNamespace(indices=_Indices()),
        milvus_client=_Milvus(),
    )


class _Dataset(Dataset):
    name = "longmemeval"

    def __init__(self) -> None:
        self.scope = Scope(org="nightly", user="question-1")
        self._seed = MemorySeed(
            "seed-1",
            "[user]: I graduated with a degree in Business Administration.",
            self.scope,
            tags=["s1"],
            source_session_id="s1",
            answer_session_ids=("s1",),
            question_type="single-session-user",
        )
        self._query = QueryCase(
            query_id="e47becba",
            text="What degree did I graduate with?",
            scope=self.scope,
            relevant_keys={"seed-1"},
            expected_answer="Business Administration",
            top_k=200,
            metadata={
                "query_id": "e47becba",
                "question_type": "single-session-user",
                "answer_session_ids": "s1",
                "question_date": "2023/05/30 (Tue) 17:27",
                "answer_cutoff": "50",
                "answer_cutoffs": "50,10,20",
                "bucket": "single-session-user",
            },
        )

    def seeds(self):
        return [self._seed]

    def queries(self):
        return [self._query]


class _SUT:
    @staticmethod
    def no_source_extraction():
        class Context:
            def __enter__(self):
                return None

            def __exit__(self, *args):
                return False

        return Context()

    @staticmethod
    def assert_no_source(scope, units):
        _ = (scope, units)
        return None


class _Observer:
    @staticmethod
    def snapshot():
        return {
            "extractions": [
                {
                    "observation": {
                        "candidates": [{"candidate_id": "candidate-1"}],
                        "memory_units": [{"unit_id": "unit-1"}],
                    }
                }
            ]
        }


class _Harness:
    instances: list[_Harness] = []

    def __init__(self, config=None, artifact_dir=None):
        self.calls = {"ingest": 0, "search": 0, "artifacts": 0}
        self.artifact_dir = Path(artifact_dir)
        self._key2ids: dict[str, list[str]] = {}
        self._observer = _Observer()
        self.sut = _SUT()
        type(self).instances.append(self)

    def ingest(self, seeds):
        self.calls["ingest"] += 1
        self._key2ids = {"seed-1": ["unit-1"]}

    @staticmethod
    def persisted_units(scope):
        _ = scope
        return [
            {
                "id": "unit-1",
                "content": "The user graduated with a degree in Business Administration.",
            }
        ]

    def hydrate_key2ids(self, payload):
        self._key2ids = dict(payload["key2ids"])

    @staticmethod
    def prepare_seed_provenance(seeds):
        _ = seeds
        return None

    def run_query(self, case):
        self.calls["search"] += 1
        contents = [
            "The user graduated with a degree in Business Administration.",
            *[f"Distractor memory {index}" for index in range(1, 60)],
        ]
        dates = [f"2023-05-{day:02d}T17:27:04" for day in range(1, 31)]
        dates.extend([f"2023-04-{day:02d}T17:27:04" for day in range(1, 31)])
        context_session_ids = [["s1"], *[[f"d{index}"] for index in range(1, 60)]]
        return CaseOutcome(
            query_id=case.query_id,
            query_text=case.text,
            ranked_unit_ids=[f"unit-{index}" for index in range(len(contents))],
            relevant_unit_ids={"unit-0"},
            contents=contents,
            context_dates=dates,
            trajectory=[],
            context_message_dates=dates,
            context_event_dates=["2023-05-30T00:00:00"] * len(contents),
            context_session_ids=context_session_ids,
            memory_retrieval_e2e_wall_ms=12.5,
            storage_recall_wall_ms=2.5,
            expected_answer=case.expected_answer,
            metadata=dict(case.metadata),
            relevant_key_unit_ids={"s1": ["unit-0"]},
        )

    def write_scope_artifacts(
        self,
        scope,
        query_ids,
        persisted_units,
        extraction_snapshot=None,
    ):
        self.calls["artifacts"] += 1
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self._write_json(
            self.artifact_dir / "pre_dedup_candidates.json",
            {
                "schema_version": 1,
                "candidate_count": 1,
                "memory_unit_count": 1,
                "calls": [extraction_snapshot or {}],
            },
        )
        self._write_json(
            self.artifact_dir / "persisted_memory_units.json",
            {
                "schema_version": 1,
                "count": len(persisted_units),
                "memory_units": persisted_units,
            },
        )
        self._write_json(
            self.artifact_dir / "retrieval_audit.json",
            {
                "schema_version": 1,
                "queries": [
                    {
                        "observation": {
                            "query_id": query_ids[0],
                            "storage_recall_call_count": 1,
                            "storage_recall_wall_ms": 2.5,
                            "public_wall_ms": 12.5,
                        }
                    }
                ],
            },
        )
        self._write_json(
            self.artifact_dir / "artifact_manifest.json",
            {
                "schema_version": 1,
                "query_ids": query_ids,
                "pre_dedup_candidate_count": 1,
                "pre_dedup_memory_unit_count": 1,
                "persisted_memory_unit_count": len(persisted_units),
                "storage_recall_call_count": 1,
                "files": {},
            },
        )

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


class FormalSampleChainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.attempt = self.root / "samples/s000/attempt1"
        self.attempt_artifacts = self.attempt / "artifacts"
        self.attempt.mkdir(parents=True)
        self.attempt_artifacts.mkdir()
        (self.attempt / "run.log").write_text("", encoding="utf-8")

        self.store = RunStore(self.root / "runtime/run_store.sqlite3")
        self.artifact_store = ArtifactStore(self.root / "artifacts")
        self.upstream = _SequenceUpstream(
            [_chat_response("Business Administration")] * 3 + [_chat_response("yes")] * 3
        )
        self.upstream.start()
        self.addCleanup(self.upstream.close)

        config_path = self.root / "runtime/llm-gateway.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "revision": 1,
                    "model_routes": {MODEL: MODEL},
                    "upstreams": [
                        {
                            "id": "primary",
                            "url": f"{self.upstream.url}/chat/completions",
                            "model": MODEL,
                            "canonical_model_id": MODEL,
                            "request_timeout_seconds": 60,
                        }
                    ],
                    "credentials": [
                        {
                            "id": "upstream-key",
                            "api_key": "upstream-key",
                            "upstream_id": "primary",
                            "max_inflight": 2,
                        }
                    ],
                    "max_upstream_concurrency": 4,
                    "rpm_limit": 60,
                    "rate_limit_cooldown_seconds": 60,
                    "request_timeout_seconds": 60,
                    "quota_reset_time": "00:00",
                    "quota_reset_timezone": "Asia/Shanghai",
                    "quota_fallback_probe_interval_seconds": 3600,
                    "cache_mode": "read-write",
                    "cache_path": str(self.root / "cache/llm.sqlite3"),
                    "cache_reader_connections": 2,
                    "cache_writer_queue_size": 128,
                    "cache_zlib_level": 3,
                    "cache_busy_timeout_ms": 5000,
                    "cache_write_wait_seconds": 5,
                }
            ),
            encoding="utf-8",
        )
        self.gateway = LLMGatewayRuntime(
            local_tokens=[LOCAL_TOKEN],
            config_path=config_path,
            state_file=self.root / "runtime/llm-state.json",
            audit_jsonl=self.root / "runtime/llm-audit.jsonl",
            loader=load_llm_config,
            default_timeout_seconds=5,
            watcher_interval_seconds=0.02,
        )
        self.server = create_server(self.gateway)
        self.gateway_thread = threading.Thread(
            target=self.server.serve_forever,
            daemon=True,
        )
        self.gateway_thread.start()
        self.addCleanup(self._stop_gateway)

        self.env = patch.dict(
            os.environ,
            {
                "REDIS_URL": "redis://127.0.0.1:6379/1",
                "ES_URL": "http://127.0.0.1:9200",
                "ES_FULLTEXT_INDEX": "i2",
                "ES_FULLTEXT_INDEX_L0": "i0",
                "ES_FULLTEXT_INDEX_L1": "i1",
                "MEM_EVAL_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM_EVAL_MILVUS_COLLECTION": "c2",
                "MEM_EVAL_MILVUS_COLLECTION_L0": "c0",
                "MEM_EVAL_MILVUS_COLLECTION_L1": "c1",
                "SUT_COMMIT": "b" * 40,
                "ANSWER_JUDGE_REASONING_EFFORT": "low",
                "ANSWER_JUDGE_THINKING_ENABLED": "true",
                "LME_CLIENT_API_AUDIT_PATH": str(self.attempt / "api_audit.jsonl"),
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        _Harness.instances.clear()

    def _stop_gateway(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.gateway_thread.join(timeout=2)
        self.gateway.close()

    def _args(self) -> SimpleNamespace:
        return SimpleNamespace(
            dataset="longmemeval",
            oracle_sessions=False,
            granularity="dialogue_turn",
            dialogue_turn_max_chars=4096,
            recall_top_k=200,
            answer_cutoff=50,
            answer_cutoffs="50,10,20",
            infer=True,
            concurrency=1,
            answer_temperature=0.0,
            answer_max_tokens=16384,
            judge_temperature=0.0,
            judge_max_tokens=4096,
            llm_timeout=60.0,
            judge_model=MODEL,
            judge_base_url=f"http://127.0.0.1:{self.server.server_port}/v1",
            judge_api_key=LOCAL_TOKEN,
            judge_strict=False,
        )

    def test_full_formal_sample_chain_passes_acceptance_and_summary(self) -> None:
        args = self._args()
        memory_config = {
            "globals": {
                "chunk_size": 1024,
                "llm_token_limit_enabled": False,
            }
        }
        get_config = memory_config["globals"].get
        judge, token_limit_enabled, reasoning_effort, thinking_enabled = _build_judge(
            args,
            get_config,
        )
        protocol = _evaluation_protocol(
            args,
            memory_config,
            token_limit_enabled,
            reasoning_effort,
            thinking_enabled,
        )

        with patch(
            "mem_eval.control.sample_pipeline.EvalHarness",
            _Harness,
        ):
            pipeline_result = SamplePipeline(
                dataset=_Dataset(),
                sample_id=0,
                sample_attempt=1,
                run_id=RUN_ID,
                run_attempt_id="1",
                method_fingerprint="a" * 64,
                deployment_id="simulated-deployment",
                run_store=self.store,
                artifact_store=self.artifact_store,
                judge=judge,
                owner_id="simulated-worker",
                artifact_dir=str(self.attempt_artifacts),
                config={},
                manifest_path=self.attempt / "memory_store_manifest.json",
                report_metadata=protocol,
                ir_ks=(10, 20, 50),
                backend_factory=_backend_factory,
            ).run()

        payload = dict(pipeline_result.result_payload)
        self.assertEqual(
            payload["evaluation_protocol"]["answer_cutoffs"],
            [50, 10, 20],
        )
        self.assertEqual(payload["evaluation_protocol"]["run_store_mode"], "stage")
        self.assertEqual(
            payload["qa_records"],
            [dict(record) for record in pipeline_result.qa_records],
        )
        (self.attempt / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        check_attempt_health(
            self.attempt / "run.log",
            self.attempt / "retrieval_health.json",
        )
        build_attempt_manifest(self.attempt)
        validation = validate_sample_attempt(
            self.attempt / "result.json",
            self.attempt,
        )
        self.assertEqual(validation.attempt_dir, self.attempt)

        sample_dir = self.root / "samples/s000"
        accept_completed_sample(
            self.store,
            self.artifact_store,
            RUN_ID,
            0,
            1,
            sample_dir,
        )
        projected = json.loads((sample_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(len(projected["qa_records"]), 1)
        self.assertEqual(
            set(projected["qa_records"][0]["cutoffs"]),
            {"10", "20", "50"},
        )
        self.assertEqual(
            projected["cases"][0]["context_session_ids"][0],
            ["s1"],
        )

        dataset_path = self.root / "runtime/dataset.json"
        dataset_path.write_text(
            json.dumps([{"question_type": "single-session-user"}]),
            encoding="utf-8",
        )
        summary = summarize_run(
            self.root,
            dataset_path,
            (0,),
            RUN_ID,
            tasks=self.store.list_tasks(RUN_ID),
        )
        self.assertEqual(
            summary["valid"],
            1,
            {
                "invalid": summary["invalid"],
                "dataset": projected.get("dataset"),
                "n_queries": projected.get("n_queries"),
                "cases": len(projected.get("cases", [])),
                "qa_records": len(projected.get("qa_records", [])),
                "model_answer": bool(
                    str(projected.get("qa_records", [{}])[0].get("model_answer", "")).strip()
                ),
                "protocol": projected.get("evaluation_protocol", {}),
            },
        )
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["invalid"], [])
        self.assertEqual(summary["missing"], [])
        self.assertEqual(summary["accuracy_at_10"], 1.0)
        self.assertEqual(summary["accuracy_at_20"], 1.0)
        self.assertEqual(summary["accuracy_at_50"], 1.0)
        self.assertTrue(verify_completed_run(self.store, self.artifact_store, RUN_ID, (0,))["ok"])

        audit_rows = [
            json.loads(line)
            for line in (self.attempt / "api_audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(audit_rows), 6)
        self.assertEqual(
            [row["category"] for row in audit_rows].count("answer"),
            3,
        )
        self.assertEqual(
            [row["category"] for row in audit_rows].count("judge"),
            3,
        )
        self.assertTrue(all(row["status"] == "success" for row in audit_rows))
        self.assertTrue(all(row["reasoning_effort"] == "low" for row in audit_rows))
        cache = self.gateway.snapshot()["cache"]
        self.assertEqual(cache["hits"], 2)
        self.assertEqual(cache["misses"], 4)
        self.assertTrue(cache["balanced"])
        self.assertEqual(len(self.upstream.requests), 4)


if __name__ == "__main__":
    unittest.main()
