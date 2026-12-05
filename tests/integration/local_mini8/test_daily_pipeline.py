"""Integration tests for Agent Memory/Competitor report ingestion, CachedEmbeddingProxy, and daily orchestrator."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
TEMPLATE_DIR = REPO_ROOT / "template"
for p in (str(MINI8_DIR), str(TEMPLATE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import response_transport as rt
from daily_report import REPORT_FILENAMES, generate_report_for_run
from daily_runner import (
    _allocate_append_only_out_dir,
    _file_sha256,
    _merge_date_index_entries,
    _notify_webhook,
    _parse_endpoint_host_port,
    _probe_embedding_endpoint,
    build_daily_trend,
    build_execution_plan,
    rebuild_reports_in_date_dir,
    run_daily_suite,
    run_preflight,
    write_daily_trend,
)
from daily_runner import (
    main as runner_main,
)
from evaluation.model_access.common_call import HttpResponse
from suite_config import load_suite_config


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def _write_minimal_frozen_fixture(
    out_dir: Path,
    sampling_config: Path,
    *,
    granularity: str = "turn",
) -> None:
    _write_json(
        out_dir / "mini8-selection-manifest.json",
        {
            "selection_key": "test-sel",
            "config_sha256": _file_sha256(sampling_config),
            "longmemeval_granularity": granularity,
            "sources": {"longmemeval": {"query_count": 1, "history_count": 1}},
        },
    )
    _write_json(
        out_dir / "artifacts/canonical/queries/q1.json", {"query": {"query_id": "q1"}}
    )
    _write_json(
        out_dir / "artifacts/canonical/histories/h1.json",
        {"history": {"history_id": "h1"}},
    )


def _mock_prepare_if_needed(
    cmd: list[str],
    *,
    sampling_config: Path,
    granularity: str = "turn",
) -> None:
    if "prepare" in cmd:
        idx = cmd.index("prepare")
        _write_minimal_frozen_fixture(
            Path(cmd[idx + 1]), sampling_config, granularity=granularity
        )


def _seed_canonical_fixtures(root: Path) -> None:
    canon = root / "artifacts" / "canonical"
    _write_json(
        canon / "histories" / "h1.json",
        {
            "source_id": "longmemeval",
            "history": {
                "history_id": "h-lme-1",
                "events": [
                    {
                        "event_id": "e1",
                        "session_id": "s1",
                        "role": "user",
                        "content": "I live in Suzhou.",
                    }
                ],
            },
        },
    )
    _write_json(
        canon / "queries" / "q1.json",
        {
            "source_id": "longmemeval",
            "context_profile_id": "longmemeval_s",
            "query": {
                "query_id": "lme-q1",
                "history_id": "h-lme-1",
                "canonical_family": "single_fact_recall",
                "raw_family": "single-session-user",
                "question": "Where do I live?",
                "evaluation": {"reference_answers": ["Suzhou"]},
            },
        },
    )


class _FakeUpstream:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def post_json(self, url: str, *, headers, payload, timeout):
        self.calls.append((url, payload))
        if "input" in payload:
            data = [
                {"index": i, "embedding": [float(len(text))] * 4}
                for i, text in enumerate(payload["input"])
            ]
            doc = {
                "data": data,
                "usage": {
                    "prompt_tokens": len(payload["input"]) * 10,
                    "total_tokens": len(payload["input"]) * 10,
                },
            }
        else:
            doc = {
                "id": "resp-1",
                "choices": [
                    {"message": {"content": "Suzhou"}, "finish_reason": "stop"}
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                },
            }
        return HttpResponse(200, {}, json.dumps(doc).encode("utf-8"))


class DailyPipelineIntegrationTests(unittest.TestCase):
    def test_cached_embedding_proxy_and_llm_cache_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = {
                "MINI8_CACHE_DIR": str(tmp_path / "cache"),
                "MINI8_EMBED_DIGEST": "embed-digest-1",
                "API_BASE": "http://example.invalid/v1",
                "MINI8_LLM_RPM": "60000",
                "MINI8_EMBED_DIMENSIONS": "4",
                "LME_CLIENT_API_AUDIT_PATH": str(tmp_path / "api_audit.jsonl"),
            }
            with patch.dict(os.environ, env):
                try:
                    rt.init_vectors()
                    upstream = _FakeUpstream()
                    scope = {
                        "phase": "history_build",
                        "source_id": "longmemeval",
                        "history_id": "h-1",
                    }
                    event_log = tmp_path / "embed-cache-events.jsonl"
                    with rt.CachedEmbeddingProxy(
                        upstream_base_url="http://embed.invalid/v1",
                        expected_model="bge-test",
                        event_log_path=event_log,
                        scope_provider=lambda: dict(scope),
                        upstream_transport=upstream,
                        dimensions=4,
                    ) as proxy:
                        with httpx.Client(trust_env=False) as client:
                            r1 = client.post(
                                proxy.base_url + "/embeddings",
                                json={"model": "bge-test", "input": ["alpha", "beta"]},
                            )
                            self.assertEqual(r1.status_code, 200)
                            self.assertEqual(len(upstream.calls), 1)

                            scope.update(phase="retrieval", query_id="q-1")
                            r2 = client.post(
                                proxy.base_url + "/embeddings",
                                json={"model": "bge-test", "input": ["beta", "gamma"]},
                            )
                            self.assertEqual(r2.status_code, 200)
                            self.assertEqual(len(upstream.calls), 2)
                            self.assertEqual(upstream.calls[1][1]["input"], ["gamma"])
                            self.assertEqual(
                                r2.json()["data"][0]["embedding"], [4.0] * 4
                            )
                            self.assertEqual(
                                r2.json()["data"][1]["embedding"], [5.0] * 4
                            )

                            r3 = client.post(
                                proxy.base_url + "/embeddings",
                                json={"model": "bge-test", "input": ["alpha", "gamma"]},
                            )
                            self.assertEqual(r3.status_code, 200)
                            # Fully cached -> still only 2 upstream calls!
                            self.assertEqual(len(upstream.calls), 2)

                            mixed = {"model": "bge-test", "input": ["alpha", "new"]}
                            with patch.dict(os.environ, {"MINI8_EMBED_CACHE_MODE": "bypass"}):
                                response = client.post(proxy.base_url + "/embeddings", json=mixed)
                                self.assertEqual(response.status_code, 200)
                                self.assertEqual(upstream.calls[-1][1]["input"], ["alpha", "new"])
                            response = client.post(proxy.base_url + "/embeddings", json=mixed)
                            self.assertEqual(response.status_code, 200)
                            self.assertEqual(upstream.calls[-1][1]["input"], ["new"])

                    events = [
                        json.loads(line)
                        for line in event_log.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    self.assertEqual(len(events), 5)
                    self.assertEqual(events[0]["phase"], "history_build")
                    self.assertEqual(events[0]["hits"], 0)
                    self.assertEqual(events[1]["phase"], "retrieval")
                    self.assertEqual(events[1]["query_id"], "q-1")
                    self.assertEqual(events[1]["hits"], 1)
                    self.assertEqual(events[2]["hits"], 2)
                    self.assertEqual(events[2]["upstream"], 0)
                    self.assertEqual((events[3]["lookups"], events[3]["bypass"]), (0, 2))
                    self.assertEqual(events[4]["hits"], 1)

                    # Verify LLM cached_usage and read-only / bypass modes
                    llm_log = tmp_path / "llm-events.jsonl"
                    llm_transport = rt.LocalTransport(
                        upstream=upstream, event_log_path=llm_log
                    )
                    with rt.telemetry_scope(
                        phase="query_eval",
                        source_id="longmemeval",
                        history_id="h-1",
                        query_id="q-1",
                        top_k=50,
                    ):
                        resp1 = llm_transport.post_json(
                            "http://example.invalid/v1/chat/completions",
                            headers={
                                "X-Mem2-Stage": "answer",
                                "X-Mem2-Cache-Profile": "exact-chat-v1",
                            },
                            payload={
                                "model": "m1",
                                "messages": [{"role": "user", "content": "hi"}],
                            },
                            timeout=5,
                        )
                        self.assertEqual(resp1.header("X-Mem2-Cache-Status"), "miss")
                        # Close and reopen store to flush async writer and verify durability
                        store = rt._STORES.pop(
                            tmp_path / "cache" / "llm-responses.sqlite3", None
                        )
                        if store:
                            store.close()
                        resp2 = llm_transport.post_json(
                            "http://example.invalid/v1/chat/completions",
                            headers={
                                "X-Mem2-Stage": "answer",
                                "X-Mem2-Cache-Profile": "exact-chat-v1",
                            },
                            payload={
                                "model": "m1",
                                "messages": [{"role": "user", "content": "hi"}],
                            },
                            timeout=5,
                        )
                        self.assertEqual(resp2.header("X-Mem2-Cache-Status"), "hit")

                    bypass_transport = rt.LocalTransport(
                        upstream=upstream,
                        event_log_path=llm_log,
                        llm_cache_mode="bypass",
                    )
                    resp3 = bypass_transport.post_json(
                        "http://example.invalid/v1/chat/completions",
                        headers={
                            "X-Mem2-Stage": "answer",
                            "X-Mem2-Cache-Profile": "exact-chat-v1",
                        },
                        payload={
                            "model": "m1",
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                        timeout=5,
                    )
                    self.assertEqual(resp3.header("X-Mem2-Cache-Status"), "bypass")

                    llm_events = [
                        json.loads(line)
                        for line in llm_log.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    self.assertEqual(llm_events[1]["hits"], 1)
                    self.assertEqual(llm_events[1]["top_k"], 50)
                    self.assertEqual(llm_events[1]["cached_usage"]["total_tokens"], 120)
                    self.assertEqual(llm_events[2]["bypass"], 1)
                finally:
                    store = rt._STORES.pop(
                        tmp_path / "cache" / "llm-responses.sqlite3", None
                    )
                    if store:
                        store.close()

    def test_agent_memory_and_competitor_directory_report_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            date_dir = Path(tmp) / "2026-11-30"
            am_dir = date_dir / "agent_memory__baseline_top50"
            _seed_canonical_fixtures(am_dir)
            _write_json(
                am_dir / "run-spec.json",
                {
                    "run_date": "2026-11-30",
                    "run_id": "daily-am-1",
                    "subject": {
                        "subject_id": "agent_memory",
                        "subject_name": "Agent Memory",
                        "subject_type": "agent_memory",
                        "commit": "sut-sha",
                        "kit_commit": "kit-sha",
                    },
                    "config_group": {
                        "name": "baseline_top50",
                        "cutoffs": [50],
                        "primary_cutoff": 50,
                        "llm": {"model": "DeepSeek-V4.1-Flash-1017"},
                        "embedding": {"model": "bge-m3:567m", "dimensions": 1024},
                        "system_params": {"infer": True},
                        "cache_policy": {
                            "llm_cache_mode": "read-write",
                            "embedding_cache_mode": "read-write",
                        },
                    },
                    "selection": {
                        "selection_key": "local-mini8-v1",
                        "selection_digest": "sel-1",
                    },
                },
            )
            db_path = am_dir / "runtime" / "run_store.sqlite3"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(db_path)) as db:
                db.execute(
                    "CREATE TABLE evaluation_jobs (job_id TEXT, kind TEXT, history_id TEXT, query_id TEXT, status TEXT, updated_at TEXT)"
                )
                db.execute(
                    "INSERT INTO evaluation_jobs VALUES ('hb-1','history_build','h-lme-1',NULL,'succeeded','2026-11-30T02:00:10+08:00')"
                )
                db.execute(
                    "INSERT INTO evaluation_jobs VALUES ('qe-1','query_eval','h-lme-1','lme-q1','succeeded','2026-11-30T02:00:15+08:00')"
                )
                db.commit()
            _write_json(
                am_dir / "runtime" / "jobs" / "hb-1.json",
                {"job": {"updated_at": "2026-11-30T02:00:00+08:00"}},
            )
            _write_json(
                am_dir / "runtime" / "jobs" / "qe-1.json",
                {"job": {"updated_at": "2026-11-30T02:00:10+08:00"}},
            )
            _write_json(
                am_dir
                / "canonical-worker"
                / "history_build"
                / "hb-1"
                / "add_metrics.json",
                {"wall_ms": 9500.0},
            )
            _write_jsonl(
                am_dir
                / "canonical-worker"
                / "history_build"
                / "hb-1"
                / "cache-events.jsonl",
                [
                    {
                        "stage": "extract",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 500,
                            "completion_tokens": 100,
                            "total_tokens": 600,
                        },
                    },
                    {
                        "stage": "embedding",
                        "upstream": 0,
                        "lookups": 2,
                        "hits": 2,
                        "input_items": 2,
                        "upstream_items": 0,
                        "status": 200,
                    },
                ],
            )
            _write_jsonl(
                am_dir
                / "canonical-worker"
                / "query_eval"
                / "qe-1"
                / "cache-events.jsonl",
                [
                    {
                        "stage": "embedding",
                        "phase": "retrieval",
                        "query_id": "lme-q1",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "input_items": 1,
                        "upstream_items": 1,
                        "status": 200,
                        "usage": {"total_tokens": 12},
                    },
                    {
                        "stage": "answer",
                        "phase": "answer",
                        "query_id": "lme-q1",
                        "top_k": 50,
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 200,
                            "completion_tokens": 20,
                            "total_tokens": 220,
                        },
                    },
                    {
                        "stage": "judge",
                        "phase": "judge",
                        "query_id": "lme-q1",
                        "top_k": 50,
                        "upstream": 0,
                        "lookups": 1,
                        "hits": 1,
                        "status": 200,
                        "cached_usage": {
                            "prompt_tokens": 80,
                            "completion_tokens": 10,
                            "total_tokens": 90,
                        },
                    },
                ],
            )
            _write_json(
                am_dir / "artifacts" / "canonical" / "query-results" / "q1.json",
                {
                    "schema_version": 3,
                    "cutoffs": {
                        "50": {
                            "answer": {"answer": "Suzhou"},
                            "judge": {
                                "passed": True,
                                "rationale": "correct",
                                "primary_metric_name": "longmemeval_accuracy",
                                "primary_metric_value": 1.0,
                            },
                            "evaluation": {
                                "query_id": "lme-q1",
                                "source_id": "longmemeval",
                                "history_id": "h-lme-1",
                                "status": "succeeded",
                                "primary_metric_name": "longmemeval_accuracy",
                                "primary_metric_value": 1.0,
                                "metrics": {
                                    "memory_retrieval_e2e_wall_ms": 300.0,
                                    "answer_latency_ms": 1200.0,
                                    "judge_latency_ms": 400.0,
                                    "retrieved_context_count": 5.0,
                                },
                            },
                        }
                    },
                },
            )

            am_report, _am_paths = generate_report_for_run(am_dir)
            self.assertEqual(
                am_report["1_test_subject"]["subject_type"], "agent_memory"
            )
            self.assertEqual(
                am_report["3_question_results_and_accuracy"]["overall_accuracy"][
                    "binary_accuracy_percent"
                ],
                100.0,
            )
            self.assertEqual(
                am_report["4_question_token_usage_by_stage"]["totals_by_stage"][
                    "all_llm"
                ]["total_tokens"],
                820,
            )
            self.assertAlmostEqual(
                am_report["5_question_duration_by_stage"]["questions"][0][
                    "stages_seconds"
                ]["history_build_raw"],
                9.5,
            )
            self.assertAlmostEqual(
                am_report["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"],
                33.33,
            )
            self.assertAlmostEqual(
                am_report["6_cache_hit_rate_stats"]["embedding_cache"][
                    "item_hit_rate_percent"
                ],
                66.67,
            )
            for fname in REPORT_FILENAMES:
                self.assertTrue((am_dir / fname).is_file())

            # Now create a competitor run referencing am_dir as frozen_dir
            comp_dir = date_dir / "resurface__resurface_default_top50"
            h_slug = hashlib.sha256(b"h-lme-1").hexdigest()[:24]
            q_slug = hashlib.sha256(b"lme-q1").hexdigest()[:24]
            _write_json(
                comp_dir / "run-spec.json",
                {
                    "run_date": "2026-11-30",
                    "run_id": "daily-resurface-1",
                    "frozen_dir": str(am_dir),
                    "subject": {
                        "subject_id": "resurface",
                        "subject_name": "Resurface",
                        "subject_type": "competitor",
                        "commit": "res-sha",
                    },
                    "config_group": {
                        "name": "resurface_default_top50",
                        "cutoffs": [50],
                        "primary_cutoff": 50,
                        "system_params": {"recall_paths": ["keyword", "dense"]},
                    },
                    "selection": {
                        "selection_key": "local-mini8-v1",
                        "selection_digest": "sel-1",
                    },
                },
            )
            _write_json(
                comp_dir / f"history-{h_slug}.json",
                {
                    "source": "longmemeval",
                    "history": "h-lme-1",
                    "status": "complete",
                    "events": 1,
                    "wall_ms": 1500.0,
                },
            )
            _write_json(
                comp_dir / f"evidence-{q_slug}.json",
                {
                    "source": "longmemeval",
                    "history": "h-lme-1",
                    "query": "lme-q1",
                    "status": "complete",
                    "hits": [{"content": "Suzhou"}],
                    "wall_ms": 250.0,
                },
            )
            _write_jsonl(
                comp_dir / "cache-events.jsonl",
                [
                    {
                        "stage": "embedding",
                        "phase": "history_build",
                        "source_id": "longmemeval",
                        "history_id": "h-lme-1",
                        "upstream": 0,
                        "lookups": 1,
                        "hits": 1,
                        "input_items": 1,
                        "upstream_items": 0,
                        "status": 200,
                    },
                    {
                        "stage": "embedding",
                        "phase": "retrieval",
                        "source_id": "longmemeval",
                        "history_id": "h-lme-1",
                        "query_id": "lme-q1",
                        "upstream": 0,
                        "lookups": 1,
                        "hits": 1,
                        "input_items": 1,
                        "upstream_items": 0,
                        "status": 200,
                    },
                ],
            )
            score_dir = comp_dir / "scores" / q_slug / "50"
            _write_json(
                score_dir / "result.json",
                {
                    "source": "longmemeval",
                    "query": "lme-q1",
                    "history": "h-lme-1",
                    "depth": 50,
                    "status": "succeeded",
                    "actual_k": 1,
                    "answer": "Suzhou",
                    "judge": {
                        "passed": True,
                        "rationale": "ok",
                        "primary_metric_name": "longmemeval_accuracy",
                        "primary_metric_value": 1.0,
                    },
                    "retrieval_latency_ms": 250.0,
                    "answer_latency_ms": 800.0,
                    "judge_latency_ms": 300.0,
                },
            )
            _write_jsonl(
                score_dir / "cache-events.jsonl",
                [
                    {
                        "stage": "answer",
                        "upstream": 1,
                        "lookups": 1,
                        "hits": 0,
                        "status": 200,
                        "usage": {
                            "prompt_tokens": 150,
                            "completion_tokens": 10,
                            "total_tokens": 160,
                        },
                    },
                    {
                        "stage": "judge",
                        "upstream": 0,
                        "lookups": 1,
                        "hits": 1,
                        "status": 200,
                        "cached_usage": {
                            "prompt_tokens": 60,
                            "completion_tokens": 5,
                            "total_tokens": 65,
                        },
                    },
                ],
            )

            comp_report, _ = generate_report_for_run(comp_dir)
            self.assertEqual(
                comp_report["1_test_subject"]["subject_type"], "competitor"
            )
            self.assertEqual(
                comp_report["2_config_group"]["config_group"], "resurface_default_top50"
            )
            self.assertEqual(
                comp_report["4_question_token_usage_by_stage"]["totals_by_stage"][
                    "all_llm"
                ]["total_tokens"],
                160,
            )
            self.assertAlmostEqual(
                comp_report["5_question_duration_by_stage"]["questions"][0][
                    "stages_seconds"
                ]["retrieval"],
                0.25,
            )
            self.assertAlmostEqual(
                comp_report["6_cache_hit_rate_stats"]["embedding_cache"][
                    "item_hit_rate_percent"
                ],
                100.0,
            )
            self.assertAlmostEqual(
                comp_report["6_cache_hit_rate_stats"]["llm_cache"]["hit_rate_percent"],
                50.0,
            )

            # Rebuild full date directory index + daily summary offline
            rebuilt = rebuild_reports_in_date_dir(date_dir)
            self.assertEqual(rebuilt["rebuilt"], 2)
            idx_json = json.loads(
                (date_dir / "daily-suite-index.json").read_text(encoding="utf-8")
            )
            self.assertEqual(idx_json["target_count"], 2)
            self.assertEqual(idx_json["succeeded_targets"], 2)
            self.assertTrue((date_dir / "daily-suite-index.md").is_file())
            self.assertTrue((date_dir / "daily-summary.json").is_file())
            self.assertTrue((date_dir / "daily-summary.md").is_file())
            self.assertTrue((date_dir / "daily-summary.html").is_file())
            sum_doc = json.loads(
                (date_dir / "daily-summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(sum_doc["total_subject_runs"], 2)
            self.assertEqual(sum_doc["selection_group_count"], 1)

    def test_daily_runner_plan_and_failure_isolation(self) -> None:
        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            plan = build_execution_plan(
                suite, run_date="2026-11-30", reports_root=reports_root
            )
            self.assertEqual(plan["target_count"], 4)
            self.assertTrue(
                plan["targets"][0]["output_dir"].endswith(
                    "2026-11-30/agent_memory__baseline_top50"
                )
            )

            invocations: list[list[str]] = []
            default_sampling = suite.select_targets()[0].sampling_config

            def fake_exec(cmd, cwd, env):
                cmd_list = [str(c) for c in cmd]
                invocations.append(cmd_list)
                # Fail only the first target's `run` step, succeed all others
                if "agent_memory__baseline_top50" in cmd_list and "run" in cmd_list:
                    return 1
                _mock_prepare_if_needed(cmd_list, sampling_config=default_sampling)
                return 0

            code, summary = run_daily_suite(
                suite,
                run_date="2026-11-30",
                reports_root=reports_root,
                executor=fake_exec,
            )
            # One target failed -> overall exit code 1, but ALL 4 targets still executed!
            self.assertEqual(code, 1)
            self.assertEqual(len(summary["entries"]), 4)
            statuses = {e["target_id"]: e["status"] for e in summary["entries"]}
            self.assertEqual(statuses["agent_memory__baseline_top50"], "failed")
            self.assertEqual(
                statuses["agent_memory__infer_false_keyword_top50"], "succeeded"
            )
            self.assertEqual(statuses["resurface__default_top50"], "succeeded")
            self.assertEqual(statuses["mnemotree__default_top50"], "succeeded")
            self.assertTrue(
                (reports_root / "2026-11-30" / "daily-suite-index.md").is_file()
            )
            self.assertTrue(
                (reports_root / "2026-11-30" / "daily-summary.md").is_file()
            )
            self.assertTrue(
                (reports_root / "2026-11-30" / "daily-summary.html").is_file()
            )
            self.assertTrue((reports_root / "daily-trend.json").is_file())
            self.assertTrue((reports_root / "daily-trend.md").is_file())

    def test_global_lock_cross_day_and_competitor_frozen_fallback(self) -> None:
        import fcntl

        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            reports_root.mkdir(parents=True, exist_ok=True)
            lock_path = reports_root / ".daily-suite.lock"
            with lock_path.open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(SystemExit) as ctx:
                    run_daily_suite(
                        suite,
                        run_date="2026-12-01",
                        reports_root=reports_root,
                        executor=lambda cmd, cwd, env: 0,
                    )
                self.assertIn("already active", str(ctx.exception))
                # Rejected lock attempt must not leave an empty date directory behind.
                self.assertFalse((reports_root / "2026-12-01").exists())

            # If agent_memory prepare fails, competitors should auto-prepare sampling-scoped _frozen_selection_*
            invocations: list[list[str]] = []
            daily_sampling = suite.select_targets(
                target_ids=("resurface__default_top50",)
            )[0].sampling_config
            daily_sha8 = _file_sha256(daily_sampling)[:8]

            def fail_agent_prepare(cmd, cwd, env):
                cmd_list = [str(c) for c in cmd]
                invocations.append(cmd_list)
                if "prepare" in cmd_list and "_frozen_selection_" not in " ".join(
                    cmd_list
                ):
                    return 1
                _mock_prepare_if_needed(cmd_list, sampling_config=daily_sampling)
                return 0

            code, summary = run_daily_suite(
                suite,
                run_date="2026-12-01",
                reports_root=reports_root,
                target_ids=(
                    "agent_memory__baseline_top50",
                    "resurface__default_top50",
                ),
                executor=fail_agent_prepare,
            )
            self.assertEqual(code, 1)
            statuses = {e["target_id"]: e["status"] for e in summary["entries"]}
            self.assertEqual(statuses["agent_memory__baseline_top50"], "failed")
            self.assertEqual(statuses["resurface__default_top50"], "succeeded")
            self.assertTrue(
                any(
                    "prepare" in c
                    and f"_frozen_selection_{daily_sha8}_turn" in " ".join(c)
                    for c in invocations
                )
            )

            # Critical #1: empty or non-existent --frozen-dir must fail closed (never 0-question false green!)
            empty_frozen = Path(tmp) / "empty-frozen"
            empty_frozen.mkdir()
            code_empty, summary_empty = run_daily_suite(
                suite,
                run_date="2026-12-01",
                reports_root=reports_root,
                target_ids=("resurface__default_top50",),
                frozen_dir_override=empty_frozen,
                executor=lambda cmd, cwd, env: 0,
            )
            self.assertEqual(code_empty, 1)
            self.assertIn(
                "missing mini8-selection-manifest.json",
                summary_empty["entries"][0]["error"],
            )

            # Critical #1: prepare returning 0 without writing artifacts must fail closed too!
            code_noop, summary_noop = run_daily_suite(
                suite,
                run_date="2026-12-03",
                reports_root=reports_root,
                target_ids=("resurface__default_top50",),
                executor=lambda cmd, cwd, env: 0,
            )
            self.assertEqual(code_noop, 1)
            self.assertIn(
                "missing mini8-selection-manifest.json",
                summary_noop["entries"][0]["error"],
            )

            # Fail-closed when a pre-existing _frozen_selection_<sha8>_turn has mismatched manifest or truncated queries
            stale_dir = (
                reports_root / "2026-12-01" / f"_frozen_selection_{daily_sha8}_turn"
            )
            _write_json(
                stale_dir / "mini8-selection-manifest.json",
                {
                    "config_sha256": "wrong-sha",
                    "longmemeval_granularity": "turn",
                    "sources": {"longmemeval": {"query_count": 1, "history_count": 1}},
                },
            )
            _write_json(stale_dir / "artifacts/canonical/queries/q1.json", {})
            _write_json(stale_dir / "artifacts/canonical/histories/h1.json", {})
            code_bad, summary_bad = run_daily_suite(
                suite,
                run_date="2026-12-01",
                reports_root=reports_root,
                target_ids=("resurface__default_top50",),
                executor=lambda cmd, cwd, env: 0,
            )
            self.assertEqual(code_bad, 1)
            self.assertIn("sampling mismatch", summary_bad["entries"][0]["error"])

            # Now fix config_sha256 but truncate query artifacts -> must fail closed too!
            daily_sha_full = _file_sha256(daily_sampling)
            _write_json(
                stale_dir / "mini8-selection-manifest.json",
                {
                    "config_sha256": daily_sha_full,
                    "longmemeval_granularity": "turn",
                    "sources": {"longmemeval": {"query_count": 3, "history_count": 1}},
                },
            )
            code_trunc, summary_trunc = run_daily_suite(
                suite,
                run_date="2026-12-01",
                reports_root=reports_root,
                target_ids=("resurface__default_top50",),
                executor=lambda cmd, cwd, env: 0,
            )
            self.assertEqual(code_trunc, 1)
            self.assertIn(
                "expected 3 query artifacts", summary_trunc["entries"][0]["error"]
            )

            # Smoke (8-question) on same date uses a distinct _frozen_selection_<smoke_sha8>_turn_smoke dir
            smoke_suite = load_suite_config(
                MINI8_DIR / "daily_suite.yml",
                env={"MINI8_SAMPLING_CONFIG": "sampling.yml"},
            )
            smoke_sampling = smoke_suite.select_targets(
                target_ids=("resurface__default_top50",)
            )[0].sampling_config
            smoke_sha8 = _file_sha256(smoke_sampling)[:8]
            self.assertNotEqual(smoke_sha8, daily_sha8)
            smoke_invocations: list[list[str]] = []

            def smoke_exec(cmd, cwd, env):
                cmd_list = [str(x) for x in cmd]
                smoke_invocations.append(cmd_list)
                _mock_prepare_if_needed(cmd_list, sampling_config=smoke_sampling)
                return 0

            code_smoke, _ = run_daily_suite(
                smoke_suite,
                run_date="2026-12-01",
                reports_root=reports_root,
                target_ids=("resurface__default_top50",),
                run_tag="smoke",
                executor=smoke_exec,
            )
            self.assertEqual(code_smoke, 0)
            self.assertTrue(
                any(
                    f"_frozen_selection_{smoke_sha8}_turn_smoke" in " ".join(c)
                    for c in smoke_invocations
                )
            )

            # Required #8: same sampling YAML with different granularity (session) gets distinct dir
            sess_yaml = Path(tmp) / "session_suite.yml"
            sess_yaml.write_text(
                (MINI8_DIR / "daily_suite.yml")
                .read_text(encoding="utf-8")
                .replace(
                    "longmemeval_granularity: turn", "longmemeval_granularity: session"
                ),
                encoding="utf-8",
            )
            sess_suite = load_suite_config(
                sess_yaml,
                env={"MINI8_SAMPLING_CONFIG": str(daily_sampling)},
            )
            sess_invocations: list[list[str]] = []

            def sess_exec(cmd, cwd, env):
                cmd_list = [str(x) for x in cmd]
                sess_invocations.append(cmd_list)
                _mock_prepare_if_needed(
                    cmd_list, sampling_config=daily_sampling, granularity="session"
                )
                return 0

            code_sess, _ = run_daily_suite(
                sess_suite,
                run_date="2026-12-01",
                reports_root=reports_root,
                target_ids=("resurface__default_top50",),
                executor=sess_exec,
            )
            self.assertEqual(code_sess, 0)
            self.assertTrue(
                any(
                    f"_frozen_selection_{daily_sha8}_session" in " ".join(c)
                    for c in sess_invocations
                )
            )

    def test_preflight_checks_dataset_files_and_competitor_repos(self) -> None:
        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        targets = suite.select_targets(
            target_ids=("agent_memory__baseline_top50", "resurface__default_top50")
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "datasets"
            sut_dir = root / "sut"
            work_dir = root / "env"
            data_dir.mkdir()
            sut_dir.mkdir()
            work_dir.mkdir()
            # Missing dataset files and Resurface repo -> fail
            with patch.dict(
                os.environ,
                {
                    "API_KEY": "test-key",
                    "MINI8_DATA": str(data_dir),
                    "MINI8_CACHE_DIR": str(root / "cache"),
                    "MINI8_SUT": str(sut_dir),
                    "MINI8_WORK": str(work_dir),
                },
                clear=False,
            ):
                res_fail = run_preflight(suite, targets)
                self.assertFalse(res_fail["ok"])
                failed_names = {c["check"] for c in res_fail["checks"] if not c["ok"]}
                self.assertIn("competitor_repo:resurface__default_top50", failed_names)
                self.assertIn(
                    "dataset_file:longmemeval:longmemeval_s_cleaned.json", failed_names
                )

                # Create all required dataset files and Resurface repo -> pass
                for rel in (
                    "longmemeval_s_cleaned.json",
                    "locomo/data/public/questions.jsonl",
                    "locomo/data/public/conversations.jsonl",
                    "personamem/benchmark/text/benchmark.csv",
                    "beam/data/100K-00000-of-00001.parquet",
                ):
                    p = data_dir / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("{}", encoding="utf-8")
                (work_dir / "Resurface").mkdir()
                res_ok = run_preflight(suite, targets)
                self.assertTrue(res_ok["ok"], res_ok)

    def test_multi_day_trend_preserves_reports_and_computes_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            for day, score_pct in (("2026-11-29", 62.5), ("2026-11-30", 67.25)):
                run_dir = reports_root / day / "agent_memory__baseline_top50"
                _write_json(
                    run_dir / "daily_eval_report.json",
                    {
                        "1_test_subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "subject_type": "agent_memory",
                            "commit": "abc123456789",
                            "run_date": day,
                            "total_wall_seconds": 120.5,
                            "selection": {"selection_key": "daily-v1"},
                        },
                        "2_config_group": {"config_group": "baseline_top50"},
                        "3_question_results_and_accuracy": {
                            "overall_accuracy": {
                                "planned_questions": 390,
                                "succeeded_questions": 390,
                                "overall_mean_score_percent": score_pct,
                                "binary_accuracy_percent": score_pct,
                            }
                        },
                        "4_question_token_usage_by_stage": {
                            "totals_by_stage": {
                                "all_llm": {"total_tokens": 50000},
                                "all_embedding": {"total_tokens": 10000},
                            }
                        },
                        "6_cache_hit_rate_stats": {
                            "llm_cache": {"hit_rate_percent": 40.0},
                            "embedding_cache": {"item_hit_rate_percent": 80.0},
                        },
                    },
                )
            paths = write_daily_trend(reports_root)
            trend = build_daily_trend(reports_root)
            self.assertEqual(trend["date_count"], 2)
            self.assertEqual(trend["report_count"], 2)
            self.assertIsNone(trend["rows"][0]["delta_mean_score_percent"])
            self.assertAlmostEqual(trend["rows"][1]["delta_mean_score_percent"], 4.75)
            md_text = Path(paths["markdown_path"]).read_text(encoding="utf-8")
            self.assertIn("+4.75%", md_text)
            self.assertIn("2026-11-29", md_text)
            self.assertIn("2026-11-30", md_text)

    def test_competitor_cli_import_and_sys_path_priority(self) -> None:
        # Bug 1: competitors/memory_run.py must import cleanly without pre-injected PYTHONPATH.
        clean_env = {
            k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "MINI8_KIT"}
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(MINI8_DIR / "competitors/memory_run.py"),
                "--help",
            ],
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # Bug 2: competitors/score.py must place template_dir ahead of MINI8_SUT even when
        # MINI8_SUT contains a shadowing evaluation/ directory.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_sut = root / "agent-memory"
            (fake_sut / "evaluation").mkdir(parents=True)
            (fake_sut / "evaluation" / "__init__.py").write_text("", encoding="utf-8")
            frozen = root / "frozen"
            out_dir = root / "out"
            frozen.mkdir()
            out_dir.mkdir()

            import importlib.util

            spec = importlib.util.spec_from_file_location(
                "competitor_score_mod", MINI8_DIR / "competitors/score.py"
            )
            assert spec is not None and spec.loader is not None
            score_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(score_mod)

            observed_order: list[str] = []

            def fake_score_competitor(*args, **kwargs):
                observed_order.extend(sys.path[:3])
                return 0

            saved_path = list(sys.path)
            try:
                # Pre-insert fake_sut at front to prove score.py reorders template ahead of sut.
                sys.path.insert(0, str(fake_sut))
                with (
                    patch.dict(
                        os.environ,
                        {
                            "MINI8_SUT": str(fake_sut),
                            "MINI8_KIT": str(REPO_ROOT),
                            "DAILY_BENCH_ROOT": str(root),
                        },
                        clear=False,
                    ),
                    patch.object(score_mod, "score_competitor", fake_score_competitor),
                ):
                    rc = score_mod.main(
                        [
                            "--target",
                            "resurface__default_top50",
                            "--frozen-dir",
                            str(frozen),
                            "--out",
                            str(out_dir),
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(observed_order[0], str(MINI8_DIR))
                self.assertEqual(observed_order[1], str(TEMPLATE_DIR))
                self.assertEqual(observed_order[2], str(fake_sut.resolve()))
            finally:
                sys.path[:] = saved_path

    def test_hosted_embedding_auth_proxy_and_storage_defaults(self) -> None:
        # Bug 3: proxy trust_env policy distinguishes loopback vs remote URLs.
        with patch.dict(os.environ, {"MINI8_HTTP_TRUST_ENV": "auto"}, clear=False):
            self.assertFalse(rt.should_trust_env("http://127.0.0.1:11434/v1"))
            self.assertFalse(rt.should_trust_env("http://localhost:11434/v1"))
            self.assertTrue(rt.should_trust_env("https://api.jina.ai/v1"))
        with patch.dict(os.environ, {"MINI8_HTTP_TRUST_ENV": "false"}, clear=False):
            self.assertFalse(rt.should_trust_env("https://api.jina.ai/v1"))

        # Bug 3: CachedEmbeddingProxy injects Bearer auth when client (e.g. Resurface) omits it.
        seen_headers: list[dict[str, str]] = []

        class _AuthCapturingUpstream(_FakeUpstream):
            def post_json(self, url, *, headers, payload, timeout):
                seen_headers.append(dict(headers))
                return super().post_json(
                    url, headers=headers, payload=payload, timeout=timeout
                )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = {
                "MINI8_CACHE_DIR": str(tmp_path / "cache"),
                "MINI8_EMBED_DIGEST": "remote:https://api.jina.ai/v1|jina-embeddings-v3",
                "MINI8_EMBED_DIMENSIONS": "4",
                "EMBED_API_KEY": "jina-test-token",
            }
            with patch.dict(os.environ, env, clear=False):
                rt.init_vectors()
                with rt.CachedEmbeddingProxy(
                    upstream_base_url="https://api.jina.ai/v1",
                    expected_model="jina-embeddings-v3",
                    event_log_path=tmp_path / "events.jsonl",
                    scope_provider=lambda: {"phase": "retrieval"},
                    upstream_transport=_AuthCapturingUpstream(),
                    dimensions=4,
                    api_key="jina-test-token",
                ) as proxy:
                    with httpx.Client(trust_env=False) as client:
                        # Even when client sends placeholder `Bearer ollama`, proxy must prefer real outer.api_key!
                        resp = client.post(
                            proxy.base_url + "/embeddings",
                            headers={"Authorization": "Bearer ollama"},
                            json={"model": "jina-embeddings-v3", "input": ["hello"]},
                        )
                        self.assertEqual(resp.status_code, 200)
                self.assertEqual(
                    seen_headers[0].get("Authorization"), "Bearer jina-test-token"
                )

        # Bug 3: ensure_embedding sends Bearer header & tolerates 404 on remote /models.
        import run as run_mod

        captured_reqs: list[tuple[str, dict[str, str]]] = []

        class _MockResp:
            def __init__(self, status_code: int, payload: dict) -> None:
                self.status_code = status_code
                self._payload = payload

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {self.status_code}",
                        request=httpx.Request("GET", "https://api.jina.ai/v1"),
                        response=httpx.Response(self.status_code),
                    )

            def json(self) -> dict:
                return self._payload

        class _FakeClient:
            def __init__(self, *, timeout, trust_env, headers=None, **kwargs) -> None:
                self.trust_env = trust_env
                self.headers = dict(headers or {})

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def get(self, url, **kwargs):
                captured_reqs.append((f"GET {url}", dict(self.headers)))
                return _MockResp(404, {})

            def post(self, url, **kwargs):
                captured_reqs.append((f"POST {url}", dict(self.headers)))
                return _MockResp(200, {"data": [{"embedding": [0.1, 0.2, 0.3, 0.4]}]})

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(
                    os.environ,
                    {
                        "EMBED_BASE_URL": "https://api.jina.ai/v1",
                        "EMBED_MODEL_NAME": "jina-embeddings-v3",
                        "EMBED_API_KEY": "jina-test-token",
                        "MINI8_CACHE_DIR": tmp,
                        "MINI8_EMBED_DIGEST": "",
                    },
                    clear=False,
                ),
                patch.object(httpx, "Client", _FakeClient),
            ):
                run_mod.ensure_embedding(Path(tmp), expected_dimensions=4)
                digest = run_mod.configure_cache()
                self.assertEqual(
                    digest, "remote:https://api.jina.ai/v1|jina-embeddings-v3"
                )
                # A self-hosted OpenAI-compatible embedding service can omit
                # both the optional model listing and Ollama-specific routes.
                with patch.dict(os.environ, {
                    "EMBED_BASE_URL": "http://localhost:8812/v1",
                    "MINI8_EMBED_DIGEST": "", "MINI8_SDK_PROFILE": "1",
                }):
                    run_mod.ensure_embedding(Path(tmp), expected_dimensions=4)
                    self.assertEqual(run_mod.configure_cache(), "remote:http://localhost:8812/v1|jina-embeddings-v3")
        self.assertEqual(
            captured_reqs[0],
            (
                "GET https://api.jina.ai/v1/models",
                {"Authorization": "Bearer jina-test-token"},
            ),
        )
        self.assertEqual(
            captured_reqs[1],
            (
                "POST https://api.jina.ai/v1/embeddings",
                {"Authorization": "Bearer jina-test-token"},
            ),
        )

        # Required #3: HTML/non-JSON 200 on /api/tags must fall back to remote:<url>|<model> cleanly.
        class _HtmlTagsClient:
            def __init__(self, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def get(self, url, **kwargs):
                class _HtmlResp:
                    status_code = 200

                    def json(self):
                        raise ValueError("not JSON")

                return _HtmlResp()

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(
                    os.environ,
                    {
                        "EMBED_BASE_URL": "https://api.jina.ai/v1",
                        "EMBED_MODEL_NAME": "jina-embeddings-v3",
                        "EMBED_API_KEY": "jina-test-token",
                        "MINI8_CACHE_DIR": tmp,
                        "MINI8_EMBED_DIGEST": "",
                    },
                    clear=False,
                ),
                patch.object(httpx, "Client", _HtmlTagsClient),
            ):
                digest_html = run_mod.configure_cache()
                self.assertEqual(
                    digest_html, "remote:https://api.jina.ai/v1|jina-embeddings-v3"
                )

        # Bug 4 & Required #2: run._storage_defaults overwrites empty strings AND splits multi-host ES_HOSTS.
        cleaned_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {"REDIS_PORT", "ES_HOSTS", "ES_URL", "MILVUS_LOW", "MILVUS_HIGH"}
        }
        cleaned_env.update({"REDIS_PORT": "", "ES_HOSTS": "", "MILVUS_LOW": ""})
        with patch.dict(os.environ, cleaned_env, clear=True):
            redis_port, es_hosts, milvus_uris = run_mod._storage_defaults()
            self.assertEqual(redis_port, 16483)
            self.assertEqual(es_hosts, ["http://127.0.0.1:19200"])
            self.assertEqual(milvus_uris, ("http://127.0.0.1:19539",))
            self.assertEqual(os.environ["REDIS_PORT"], "16483")
            self.assertEqual(os.environ["ES_HOSTS"], "http://127.0.0.1:19200")
        with patch.dict(
            os.environ,
            {"ES_HOSTS": "http://127.0.0.1:19200, http://127.0.0.1:19201"},
            clear=False,
        ):
            _, multi_es, _ = run_mod._storage_defaults()
            self.assertEqual(
                multi_es, ["http://127.0.0.1:19200", "http://127.0.0.1:19201"]
            )

    def test_same_day_incremental_rerun_preserves_daily_suite_index(self) -> None:
        # Bug 5: rerunning a single target with --run-tag on the same day must merge into
        # daily-suite-index.{json,md} instead of wiping earlier targets.
        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        default_sampling = suite.select_targets()[0].sampling_config

        def mock_ok_exec(cmd, cwd, env):
            _mock_prepare_if_needed(
                [str(c) for c in cmd], sampling_config=default_sampling
            )
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            code1, _ = run_daily_suite(
                suite,
                run_date="2026-12-02",
                reports_root=reports_root,
                target_ids=("agent_memory__baseline_top50", "resurface__default_top50"),
                executor=mock_ok_exec,
            )
            self.assertEqual(code1, 0)

            code2, summary2 = run_daily_suite(
                suite,
                run_date="2026-12-02",
                reports_root=reports_root,
                target_ids=("agent_memory__baseline_top50",),
                run_tag="warm",
                executor=mock_ok_exec,
            )
            self.assertEqual(code2, 0)
            self.assertEqual(len(summary2["entries"]), 1)

            index_doc = json.loads(
                (reports_root / "2026-12-02" / "daily-suite-index.json").read_text(
                    encoding="utf-8"
                )
            )
            output_dirs = {row["output_dir"] for row in index_doc["reports"]}
            self.assertEqual(
                output_dirs,
                {
                    "agent_memory__baseline_top50",
                    "agent_memory__baseline_top50__warm",
                    "resurface__resurface_default_top50",
                },
            )
            self.assertEqual(index_doc["target_count"], 3)
            self.assertEqual(index_doc["succeeded_targets"], 3)

            # Required #4: a single corrupt report inside an existing index must not drop sibling entries
            corrupt_dir = (
                reports_root / "2026-12-02" / "resurface__resurface_default_top50"
            )
            (corrupt_dir / "daily_eval_report.json").write_text(
                "{corrupt", encoding="utf-8"
            )
            merged = _merge_date_index_entries(reports_root / "2026-12-02", [])
            self.assertIn(
                "agent_memory__baseline_top50", {m["output_dir"] for m in merged}
            )
            self.assertIn(
                "agent_memory__baseline_top50__warm", {m["output_dir"] for m in merged}
            )

            # Required #9: summary CLI fails closed on non-existent date without creating directory
            rc_missing = runner_main(
                ["summary", "--date", "2026-11-99", "--reports-root", str(reports_root)]
            )
            self.assertEqual(rc_missing, 2)
            self.assertFalse((reports_root / "2026-11-99").exists())

            # Optional: invalid --run-tag (path traversal) is rejected
            with self.assertRaises(ValueError):
                build_execution_plan(
                    suite,
                    run_date="2026-12-02",
                    reports_root=reports_root,
                    run_tag="../escape",
                )

    def test_trend_isolates_selection_key_incomplete_runs_and_corrupt_reports(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"

            def _make_rep(
                day: str,
                folder: str,
                *,
                selection_key: str,
                planned: int,
                succeeded: int,
                score: float,
                started_at: str,
            ) -> None:
                _write_json(
                    reports_root / day / folder / "daily_eval_report.json",
                    {
                        "generated_at": started_at,
                        "1_test_subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "subject_type": "agent_memory",
                            "commit": "abc123456789",
                            "run_date": day,
                            "started_at": started_at,
                            "total_wall_seconds": 100.0,
                            "selection": {"selection_key": selection_key},
                        },
                        "2_config_group": {"config_group": "baseline_top50"},
                        "3_question_results_and_accuracy": {
                            "overall_accuracy": {
                                "planned_questions": planned,
                                "succeeded_questions": succeeded,
                                "overall_mean_score_percent": score,
                                "binary_accuracy_percent": score,
                            }
                        },
                        "4_question_token_usage_by_stage": {
                            "totals_by_stage": {
                                "all_llm": {"total_tokens": 1000},
                                "all_embedding": {"total_tokens": 100},
                            }
                        },
                        "6_cache_hit_rate_stats": {
                            "llm_cache": {"hit_rate_percent": 10.0},
                            "embedding_cache": {"item_hit_rate_percent": 20.0},
                        },
                    },
                )

            # Day 1: complete 390-question daily-v1 baseline = 60.0%
            _make_rep(
                "2026-11-29",
                "agent_memory__baseline_top50",
                selection_key="daily-v1",
                planned=390,
                succeeded=390,
                score=60.0,
                started_at="2026-11-29T02:00:00+08:00",
            )
            # Day 2 morning: 8-question smoke (local-mini8-v1) = 90.0% -> must NOT affect daily-v1 delta!
            _make_rep(
                "2026-11-30",
                "agent_memory__baseline_top50__z_smoke",
                selection_key="local-mini8-v1",
                planned=8,
                succeeded=8,
                score=90.0,
                started_at="2026-11-30T01:00:00+08:00",
            )
            # Day 2: incomplete daily-v1 run (100/390) = 20.0% -> must NOT pollute daily-v1 baseline!
            _make_rep(
                "2026-11-30",
                "agent_memory__baseline_top50__b_partial",
                selection_key="daily-v1",
                planned=390,
                succeeded=100,
                score=20.0,
                started_at="2026-11-30T02:00:00+08:00",
            )
            # Day 2 later (alphabetically earlier dir name 'a_final' to verify chronological sort!):
            # complete daily-v1 = 65.5% -> delta must be +5.5 vs Day 1 (NOT +45.5 vs partial or -24.5 vs smoke!)
            _make_rep(
                "2026-11-30",
                "agent_memory__baseline_top50__a_final",
                selection_key="daily-v1",
                planned=390,
                succeeded=390,
                score=65.5,
                started_at="2026-11-30T05:00:00+08:00",
            )
            # Corrupted report with null section -> must be skipped without crashing!
            _write_json(
                reports_root / "2026-11-30" / "corrupt__run" / "daily_eval_report.json",
                {
                    "1_test_subject": None,
                    "2_config_group": {},
                    "3_question_results_and_accuracy": {"overall_accuracy": {}},
                    "4_question_token_usage_by_stage": {"totals_by_stage": {}},
                    "6_cache_hit_rate_stats": {},
                },
            )

            paths = write_daily_trend(reports_root)
            trend = build_daily_trend(reports_root)
            self.assertEqual(trend["report_count"], 4)
            by_dir = {Path(r["run_dir"]).name: r for r in trend["rows"]}
            self.assertIsNone(
                by_dir["agent_memory__baseline_top50__z_smoke"][
                    "delta_mean_score_percent"
                ]
            )
            self.assertIsNone(
                by_dir["agent_memory__baseline_top50__b_partial"][
                    "delta_mean_score_percent"
                ]
            )
            self.assertFalse(
                by_dir["agent_memory__baseline_top50__b_partial"]["is_complete"]
            )
            self.assertAlmostEqual(
                by_dir["agent_memory__baseline_top50__a_final"][
                    "delta_mean_score_percent"
                ],
                5.5,
            )
            self.assertEqual(trend["primary_report_count"], 2)
            self.assertEqual(trend["archived_report_count"], 2)
            archived_names = {Path(r["run_dir"]).name for r in trend["archived_rows"]}
            self.assertEqual(
                archived_names,
                {
                    "agent_memory__baseline_top50__b_partial",
                    "agent_memory__baseline_top50__z_smoke",
                },
            )
            md_text = Path(paths["markdown_path"]).read_text(encoding="utf-8")
            self.assertIn("`daily-v1`", md_text)
            self.assertIn("`local-mini8-v1`", md_text)
            # Incomplete run must be folded into <details> archive, not in primary table!
            primary_part, _, archive_part = md_text.partition("<details>")
            self.assertIn("65.50%", primary_part)
            self.assertNotIn("100/390", primary_part)
            self.assertIn("100/390", archive_part)
            self.assertIn("未完成/失败", archive_part)

    def test_append_only_out_dir_auto_suffix_and_retry_reuse(self) -> None:
        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        target = suite.select_targets(target_ids=("agent_memory__baseline_top50",))[0]
        with tempfile.TemporaryDirectory() as tmp:
            date_dir = Path(tmp) / "2026-12-01"
            date_dir.mkdir(parents=True)
            # First run uses clean base directory
            first = _allocate_append_only_out_dir(date_dir, target)
            self.assertEqual(first.name, "agent_memory__baseline_top50")
            # Empty base dir is still reusable
            first.mkdir()
            self.assertEqual(_allocate_append_only_out_dir(date_dir, target), first)
            # Once non-empty, second run auto-appends __HHMMSS instead of overwriting
            (first / "daily_eval_report.json").write_text("{}", encoding="utf-8")
            second = _allocate_append_only_out_dir(date_dir, target)
            self.assertNotEqual(second, first)
            self.assertTrue(second.name.startswith("agent_memory__baseline_top50__"))
            # Same-second collision bumps _2 suffix
            second.mkdir()
            (second / "daily_eval_report.json").write_text("{}", encoding="utf-8")
            third = _allocate_append_only_out_dir(date_dir, target)
            self.assertNotEqual(third, first)
            self.assertNotEqual(third, second)
            # Explicit retry_failed=True reuses base dir intentionally
            reused = _allocate_append_only_out_dir(date_dir, target, retry_failed=True)
            self.assertEqual(reused, first)

            # build_execution_plan exposes output_dir_exists / will_auto_suffix hint
            plan = build_execution_plan(
                suite,
                run_date="2026-12-01",
                reports_root=Path(tmp),
                target_ids=("agent_memory__baseline_top50",),
            )
            self.assertTrue(plan["targets"][0]["output_dir_exists"])
            self.assertTrue(plan["targets"][0]["will_auto_suffix"])

            # run_daily_suite(..., retry_failed=True) fails fast on agent_memory with canonical_retry guidance
            called: list[list[str]] = []
            rc_retry, summary_retry = run_daily_suite(
                suite,
                run_date="2026-12-01",
                reports_root=Path(tmp),
                target_ids=("agent_memory__baseline_top50",),
                retry_failed=True,
                executor=lambda cmd, cwd, env: called.append(list(cmd)) or 0,
            )
            self.assertEqual(rc_retry, 1)
            self.assertEqual(called, [])
            self.assertIn("canonical_retry.py", summary_retry["entries"][0]["error"])

            # daily_runner.py summary --include-all-runs CLI forwards flag to generate_daily_summary
            summary_day = Path(tmp) / "2026-12-05"
            for folder, ts, succ in (
                ("agent_memory__baseline_top50", "2026-12-05T02:00:00+08:00", 2),
                (
                    "agent_memory__baseline_top50__030000",
                    "2026-12-05T03:00:00+08:00",
                    2,
                ),
            ):
                _write_json(
                    summary_day / folder / "daily_eval_report.json",
                    {
                        "schema_version": 1,
                        "report_kind": "daily_multi_dataset_evaluation_report",
                        "generated_at": ts,
                        "1_test_subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "subject_type": "agent_memory",
                            "commit": "abc123",
                            "run_date": "2026-12-05",
                            "started_at": ts,
                            "total_wall_seconds": 10.0,
                            "selection": {
                                "selection_key": "daily-v1",
                                "selection_digest": "d1",
                            },
                        },
                        "2_config_group": {
                            "config_group": "baseline_top50",
                            "primary_cutoff": 50,
                            "cutoffs": [50],
                        },
                        "3_question_results_and_accuracy": {
                            "primary_cutoff": 50,
                            "overall_accuracy": {
                                "planned_questions": 2,
                                "succeeded_questions": succ,
                                "overall_mean_score_percent": 50.0,
                                "binary_correct": 1,
                                "binary_total": 2,
                                "binary_accuracy_percent": 50.0,
                                "by_dataset": [],
                            },
                            "questions": [],
                        },
                        "4_question_token_usage_by_stage": {
                            "totals_by_stage": {
                                "all_llm": {"total_tokens": 100},
                                "all_embedding": {"total_tokens": 10},
                            }
                        },
                        "5_question_duration_by_stage": {"summary": {}},
                        "6_cache_hit_rate_stats": {
                            "llm_cache": {},
                            "embedding_cache": {},
                        },
                    },
                )
            rc_sum = runner_main(
                ["summary", "--date-dir", str(summary_day), "--include-all-runs"]
            )
            self.assertEqual(rc_sum, 0)
            sum_doc = json.loads(
                (summary_day / "daily-summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(sum_doc["active_subject_runs"], 2)
            self.assertEqual(sum_doc["archived_subject_runs"], 0)

    def test_preflight_services_url_parsing_milvus_high_and_corrupt_yaml(self) -> None:
        # Explicit http:// without port must use port 80 (not 11434), https:// -> 443.
        self.assertEqual(
            _parse_endpoint_host_port("http://embed.internal/v1", default_port=11434),
            ("embed.internal", 80, "embed.internal:80"),
        )
        self.assertEqual(
            _parse_endpoint_host_port("https://api.jina.ai/v1", default_port=11434),
            ("api.jina.ai", 443, "api.jina.ai:443"),
        )

        # Remote embedding probe distinguishes 404 (ok) vs 401 (auth fail).
        class _ProbeResp:
            def __init__(self, code: int) -> None:
                self.status_code = code

        class _ProbeClient:
            codes = [404, 401]

            def __init__(self, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def get(self, url, **kwargs):
                return _ProbeResp(self.codes.pop(0))

        with patch.object(httpx, "Client", _ProbeClient):
            ok_404, addr, _ = _probe_embedding_endpoint("https://api.jina.ai/v1")
            self.assertTrue(ok_404)
            self.assertEqual(addr, "api.jina.ai:443")
            ok_401, _, detail_401 = _probe_embedding_endpoint("https://api.jina.ai/v1")
            self.assertFalse(ok_401)
            self.assertIn("401", detail_401)

        # Preflight checks BOTH MILVUS_LOW and MILVUS_HIGH, comma-separated ES_HOSTS,
        # catches malformed ports cleanly, and fails closed on corrupted sampling YAML.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_yaml = root / "bad_sampling.yml"
            bad_yaml.write_text("sampling: [unclosed", encoding="utf-8")
            bad_suite = load_suite_config(
                MINI8_DIR / "daily_suite.yml",
                env={"MINI8_SAMPLING_CONFIG": str(bad_yaml)},
            )
            targets = bad_suite.select_targets(
                target_ids=("agent_memory__baseline_top50",)
            )
            probed: list[tuple[str, int]] = []

            def fake_tcp(host: str, port: int, timeout: float = 2.0) -> bool:
                probed.append((host, port))
                return True

            with (
                patch.dict(
                    os.environ,
                    {
                        "API_KEY": "k",
                        "MINI8_DATA": str(root),
                        "MINI8_CACHE_DIR": str(root / "cache"),
                        "MINI8_SUT": str(root),
                        "REDIS_PORT": "16483",
                        "ES_HOSTS": "http://127.0.0.1:19200,http://127.0.0.1:badport",
                        "MILVUS_LOW": "http://127.0.0.1:19539",
                        "MILVUS_HIGH": "http://127.0.0.1:19540",
                    },
                    clear=False,
                ),
                patch("daily_runner._tcp_reachable", fake_tcp),
            ):
                res = run_preflight(bad_suite, targets, check_services=True)
            self.assertFalse(res["ok"])
            checks_by_name = {c["check"]: c for c in res["checks"]}
            self.assertFalse(
                checks_by_name["sampling_valid:agent_memory__baseline_top50"]["ok"]
            )
            self.assertIn(("127.0.0.1", 19539), probed)
            self.assertIn(("127.0.0.1", 19540), probed)
            self.assertIn(("127.0.0.1", 19200), probed)
            # Malformed ES port produces ok=False check instead of raising ValueError
            self.assertTrue(
                any(
                    c["check"].startswith("service:elasticsearch:")
                    and not c["ok"]
                    and "invalid endpoint URL" in c["detail"]
                    for c in res["checks"]
                )
            )

            # Required #2: ES_HOSTS="," must fail closed with an explicit ok=False check!
            with (
                patch.dict(
                    os.environ,
                    {
                        "API_KEY": "k",
                        "MINI8_DATA": str(root),
                        "MINI8_CACHE_DIR": str(root / "cache"),
                        "MINI8_SUT": str(root),
                        "REDIS_PORT": "16483",
                        "ES_HOSTS": " , ",
                        "MILVUS_LOW": "http://127.0.0.1:19539",
                        "MILVUS_HIGH": "http://127.0.0.1:19539",
                    },
                    clear=False,
                ),
                patch("daily_runner._tcp_reachable", fake_tcp),
            ):
                res_comma = run_preflight(bad_suite, targets, check_services=True)
            self.assertTrue(
                any(
                    c["check"] == "service:elasticsearch" and not c["ok"]
                    for c in res_comma["checks"]
                )
            )

    def test_ensure_storage_ready_webhook_and_schedule_script(self) -> None:
        import run as run_mod

        # ensure_storage_ready: invalid mode raises ValueError
        with patch.dict(
            os.environ,
            {"MINI8_SKIP_BACKEND_UP": "false", "MINI8_BACKEND_MODE": "bogus"},
            clear=False,
        ):
            with self.assertRaises(ValueError):
                run_mod.ensure_storage_ready()

        # ensure_storage_ready: auto must NOT swallow ImportError / ValueError into Colima
        with (
            patch.dict(
                os.environ,
                {"MINI8_SKIP_BACKEND_UP": "false", "MINI8_BACKEND_MODE": "auto"},
                clear=False,
            ),
            patch.object(
                run_mod, "check_storage", side_effect=ModuleNotFoundError("no pymilvus")
            ),
            patch.object(subprocess, "run") as mock_sub,
        ):
            with self.assertRaises(ModuleNotFoundError):
                run_mod.ensure_storage_ready()
            mock_sub.assert_not_called()

        # ensure_storage_ready: non-macOS auto failure preserves root cause & __cause__
        with (
            patch.dict(
                os.environ,
                {"MINI8_SKIP_BACKEND_UP": "false", "MINI8_BACKEND_MODE": "auto"},
                clear=False,
            ),
            patch.object(
                run_mod,
                "check_storage",
                side_effect=ConnectionRefusedError("redis down"),
            ),
            patch.object(sys, "platform", "linux"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                run_mod.ensure_storage_ready()
            self.assertIn("ConnectionRefusedError: redis down", str(ctx.exception))
            self.assertIsInstance(ctx.exception.__cause__, ConnectionRefusedError)

        # ensure_storage_ready: external / MINI8_SKIP_BACKEND_UP skips backend-up.sh
        with (
            patch.dict(
                os.environ,
                {"MINI8_SKIP_BACKEND_UP": "false", "MINI8_BACKEND_MODE": "external"},
                clear=False,
            ),
            patch.object(run_mod, "check_storage") as mock_chk,
            patch.object(subprocess, "run") as mock_sub,
        ):
            run_mod.ensure_storage_ready()
            mock_chk.assert_called_once()
            mock_sub.assert_not_called()

        # _notify_webhook rejects non-http/https schemes
        bad_hook = _notify_webhook("file:///etc/passwd", payload={"ok": True})
        self.assertFalse(bad_hook["sent"])
        self.assertIn("unsupported webhook URL scheme", bad_hook["error"])

        # schedule_daily.sh: leading zeros 08:09 work cleanly, out-of-range fails, no CRON_TZ
        proc_ok = subprocess.run(
            ["bash", str(MINI8_DIR / "schedule_daily.sh"), "show-cron"],
            env={
                **os.environ,
                "DAILY_SCHEDULE_HOUR": "08",
                "DAILY_SCHEDULE_MINUTE": "09",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        self.assertTrue(proc_ok.stdout.startswith("9 8 * * * env PATH="))
        self.assertNotIn("CRON_TZ", proc_ok.stdout)
        self.assertIn("cron-bootstrap.log", proc_ok.stdout)

        proc_bad = subprocess.run(
            ["bash", str(MINI8_DIR / "schedule_daily.sh"), "show-cron"],
            env={**os.environ, "DAILY_SCHEDULE_HOUR": "25"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_bad.returncode, 0)

    def test_run_spec_prepare_backfill_and_system_exit_status(self) -> None:
        import run as run_mod

        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        target = suite.select_targets(target_ids=("agent_memory__baseline_top50",))[0]
        base_spec = target.to_run_spec(
            run_date="2026-12-01",
            run_id="daily-am-1",
            cache_dir="",
            embedding_digest="",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            spec_path = out / "run-spec.json"

            # 1. prepare writes run-spec.json with empty digest & cache_dir
            run_mod.commit_run_spec(spec_path, base_spec)
            self.assertEqual(
                json.loads(spec_path.read_text(encoding="utf-8"))["config_group"][
                    "embedding"
                ]["digest"],
                "",
            )

            # 2. run backfills resolved digest & cache_dir without failing immutability
            run_spec = json.loads(json.dumps(base_spec))
            run_spec["config_group"]["embedding"]["digest"] = (
                "remote:https://api.jina.ai/v1|jina-embeddings-v3"
            )
            run_spec["config_group"]["cache_policy"]["cache_dir"] = "/tmp/cache"
            run_mod.commit_run_spec(spec_path, run_spec)
            loaded = json.loads(spec_path.read_text(encoding="utf-8"))
            self.assertEqual(
                loaded["config_group"]["embedding"]["digest"],
                "remote:https://api.jina.ai/v1|jina-embeddings-v3",
            )
            self.assertEqual(
                loaded["config_group"]["cache_policy"]["cache_dir"], "/tmp/cache"
            )

            # 3. Re-running prepare on an already-backfilled dir preserves digest
            run_mod.commit_run_spec(spec_path, base_spec)
            self.assertEqual(
                json.loads(spec_path.read_text(encoding="utf-8"))["config_group"][
                    "embedding"
                ]["digest"],
                "remote:https://api.jina.ai/v1|jina-embeddings-v3",
            )

            # 4. Changing digest or non-backfill field fails closed!
            diff_digest = json.loads(json.dumps(run_spec))
            diff_digest["config_group"]["embedding"]["digest"] = "other-digest"
            with self.assertRaises(SystemExit):
                run_mod.commit_run_spec(spec_path, diff_digest)

            diff_model = json.loads(json.dumps(run_spec))
            diff_model["config_group"]["llm"]["model"] = "Other-Model"
            with self.assertRaises(SystemExit):
                run_mod.commit_run_spec(spec_path, diff_model)

            # 5. SystemExit during run_with_report preflight updates run-status.md to blocked + error note
            out2 = Path(tmp) / "run-sys-exit"
            out2.mkdir()
            manifest = {
                "sources": {"longmemeval": {"query_count": 1, "history_count": 1}}
            }
            with patch.object(
                run_mod,
                "ensure_storage_ready",
                side_effect=SystemExit("Frozen settings differ at test"),
            ):
                with self.assertRaises(SystemExit):
                    run_mod.run_with_report(
                        ["true"],
                        out2,
                        manifest,
                        target,
                        run_spec_base=base_spec,
                    )
            status_text = (out2 / "run-status.md").read_text(encoding="utf-8")
            self.assertIn("运行状态  blocked", status_text)
            self.assertIn("Frozen settings differ at test", status_text)

    def test_query_rewrite_enabled_coerced_to_strict_bool(self) -> None:
        from dataclasses import replace
        import run as run_mod
        from evaluation.scripts import canonical_job_worker as cjw

        suite = load_suite_config(REPO_ROOT / "local-mini8" / "daily_suite.yml")
        target = suite.select_targets(
            target_ids=("agent_memory__infer_false_keyword_top50",),
            include_disabled=True,
        )[0]
        base_cfg = {
            "memory_api": {
                "globals": {},
                "query_parser": {
                    "default": {
                        "target": "simple",
                        "params": {
                            "rewrite_enabled": "${QUERY_REWRITE_ENABLED:-false}"
                        },
                    }
                },
            }
        }
        applied = run_mod._apply_target_memory_config(base_cfg, target)
        self.assertIs(
            applied["memory_api"]["query_parser"]["default"]["params"][
                "rewrite_enabled"
            ],
            False,
        )
        # String "false" from env expansion must parse to False (not bool("false") == True),
        # params: null must not crash, and missing query_parser.default must not be fabricated.
        str_false_target = replace(
            target,
            system_params={
                **target.system_params,
                "query_rewrite_enabled": "false",
                "schema_temporal_enabled": "false",
                "infer": "false",
            },
        )
        cfg_null_params = {
            "memory_api": {
                "globals": {},
                "query_parser": {"default": {"target": "simple", "params": None}},
            }
        }
        applied_null = run_mod._apply_target_memory_config(
            cfg_null_params, str_false_target
        )
        self.assertIs(
            applied_null["memory_api"]["globals"]["schema_temporal_enabled"], False
        )
        self.assertIs(
            applied_null["memory_api"]["query_parser"]["default"]["params"][
                "rewrite_enabled"
            ],
            False,
        )
        cfg_no_parser = {"memory_api": {"globals": {}}}
        applied_no_parser = run_mod._apply_target_memory_config(
            cfg_no_parser, str_false_target
        )
        self.assertNotIn("query_parser", applied_no_parser["memory_api"])
        with patch.dict(os.environ, {}, clear=False):
            run_mod._apply_target_env(str_false_target)
            self.assertEqual(os.environ["QUERY_REWRITE_ENABLED"], "false")
            self.assertEqual(os.environ["MINI8_INFER_ENABLED"], "false")
        self.assertIs(run_mod._parse_bool_param(0), False)
        self.assertIs(run_mod._parse_bool_param(1), True)
        with self.assertRaises(ValueError):
            run_mod._parse_bool_param(2)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "memory-config.yml"
            cfg_path.write_text(
                "memory_api:\n"
                "  globals:\n"
                "    add_infer: true\n"
                "  query_parser:\n"
                "    default:\n"
                "      target: simple\n"
                "      params:\n"
                '        rewrite_enabled: "${QUERY_REWRITE_ENABLED:-false}"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"QUERY_REWRITE_ENABLED": "false"}):
                _cfg, payload = cjw._load_memory_config(cfg_path)
            self.assertIs(
                payload["query_parser"]["default"]["params"]["rewrite_enabled"],
                False,
            )
            with patch.dict(os.environ, {"QUERY_REWRITE_ENABLED": "true"}):
                _cfg, payload_true = cjw._load_memory_config(cfg_path)
            self.assertIs(
                payload_true["query_parser"]["default"]["params"]["rewrite_enabled"],
                True,
            )

    def test_master_worker_and_protocol_signatures_compatible(self) -> None:
        import inspect
        from dataclasses import replace

        import deepseek_worker
        import run as run_mod
        from evaluation.model_access.task_protocol_runner import TaskProtocolRunner

        # 1. configured_seeds accepts keyword-only infer and forwards strict bool to _native_seeds
        seen_infer: list[bool] = []

        def fake_native_seeds(history_payload, scope, *, infer: bool):
            self.assertIs(type(infer), bool)
            seen_infer.append(infer)
            return []

        with (
            patch.object(deepseek_worker, "_native_seeds", fake_native_seeds),
            patch.dict(os.environ, {"MINI8_INFER_ENABLED": "true"}, clear=False),
        ):
            deepseek_worker.configured_seeds({}, object(), infer=True)
            deepseek_worker.configured_seeds({}, object(), infer=False)
        with (
            patch.object(deepseek_worker, "_native_seeds", fake_native_seeds),
            patch.dict(os.environ, {"MINI8_INFER_ENABLED": "false"}, clear=False),
        ):
            deepseek_worker.configured_seeds({}, object(), infer=True)
        self.assertEqual(seen_infer, [True, False, False])

        # 2. recorded_ingest accepts and forwards on_turn keyword arg (canonical_job_worker.py:611)
        forwarded_kwargs: dict[str, object] = {}

        def fake_native_ingest(harness, seeds, *args, **kwargs):
            forwarded_kwargs.update(kwargs)
            return {}

        class _FakeHarness:
            class _Sut:
                def add(self, *args, **kwargs):
                    return []

            sut = _Sut()

        with tempfile.TemporaryDirectory() as tmp:
            fake_audit = Path(tmp) / "api_audit.jsonl"
            cb = lambda _seed, _ms: None  # noqa: E731
            with (
                patch.object(deepseek_worker, "_native_ingest", fake_native_ingest),
                patch.object(deepseek_worker, "audit_path", lambda: fake_audit),
            ):
                deepseek_worker.recorded_ingest(_FakeHarness(), [], on_turn=cb)
        self.assertIs(forwarded_kwargs.get("on_turn"), cb)

        # 3. Both daily_query.py and competitors/score.py pass observe_answer_input required by TaskProtocolRunner.execute
        exec_params = inspect.signature(TaskProtocolRunner.execute).parameters
        self.assertIn("observe_answer_input", exec_params)
        self.assertIn(
            "observe_answer_input=",
            (MINI8_DIR / "daily_query.py").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "observe_answer_input=",
            (MINI8_DIR / "competitors/score.py").read_text(encoding="utf-8"),
        )

        # 4. schema_temporal_enabled=True auto-enables schema_enabled=True for jiuwen_config.py
        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        base_target = suite.select_targets(
            target_ids=("agent_memory__baseline_top50",)
        )[0]
        temporal_target = replace(
            base_target,
            system_params={
                **base_target.system_params,
                "schema_temporal_enabled": True,
            },
        )
        applied = run_mod._apply_target_memory_config(
            {"memory_api": {"globals": {}}}, temporal_target
        )
        self.assertIs(applied["memory_api"]["globals"]["schema_temporal_enabled"], True)
        self.assertIs(applied["memory_api"]["globals"]["schema_enabled"], True)
        self.assertIs(applied["memory_api"]["globals"]["add_infer"], True)

        # 5. launch._parse_args accepts run.py's --method-fingerprint / --deployment-id CLI without --identity-file
        import launch as launch_mod

        parsed = launch_mod._parse_args(
            [
                "--exp",
                "/tmp/exp",
                "--run-store",
                "/tmp/exp/runtime/run_store.sqlite3",
                "--artifact-root",
                "/tmp/exp/artifacts",
                "--run-id",
                "daily-run-1",
                "--attempt-id",
                "1",
                "--method-fingerprint",
                "a" * 64,
                "--deployment-id",
                "b" * 64,
                "--sampling-config",
                "/tmp/sampling.yml",
                "--selection-manifest",
                "/tmp/manifest.json",
                "--memory-config",
                "/tmp/memory.json",
                "--workers",
                "2",
                "--prepare-only",
            ]
        )
        self.assertEqual(parsed.method_fingerprint, "a" * 64)
        self.assertEqual(parsed.deployment_id, "b" * 64)
        self.assertTrue(parsed.prepare_only)
        self.assertEqual(parsed.workers, 2)

        # 6. daily_query.query_job writes schema_version=4 results accepted by CanonicalLauncher._collect_evaluations()
        from types import SimpleNamespace

        import daily_query as dq_mod
        from evaluation.contracts.benchmark import (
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
        from evaluation.control.canonical_launcher import (
            CanonicalLauncher,
            CanonicalRunIdentity,
            history_build_path,
            query_result_path,
        )
        from evaluation.storage.artifact_store import ArtifactStore
        from evaluation.storage.run_store import RunStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            art_root = root / "artifacts"
            out_dir = root / "out"
            out_dir.mkdir(parents=True)
            hist_case = HistoryCase(
                history_id="h-v4",
                dataset_id="locomo_refined",
                source_version="source-v1",
                context_profile_id="full",
                scope_org="locomo_refined",
                scope_user="h-v4",
                events=(
                    HistoryEvent(
                        event_id="D1:1",
                        turn_id="1",
                        session_id="D1",
                        role="user",
                        content="I baked a chocolate tart.",
                        timestamp="2022-10-05T14:00:00",
                    ),
                ),
            )
            q_case = QueryCase(
                query_id="q-v4",
                history_id="h-v4",
                question="What did Joanna bake?",
                canonical_family=TaskFamily.SINGLE_FACT_RECALL,
                raw_family="single_fact",
                response_contract=ResponseContract.OPEN_ENDED,
                question_time="2022-10-06",
                evaluation=EvaluationSpec(
                    profile_id="locomo-refined-v1.0.0",
                    qa_prompt_profile_id="daily-native-v1",
                    reference_answers=("chocolate tart",),
                ),
                evidence_event_ids=("D1:1",),
            )
            counts = {"single_fact_recall": 1}
            bundle = SelectedBenchmarkBundle(
                source_id="locomo_refined",
                source_version="source-v1",
                mapping_version="mapping-v1",
                context_profile=ContextProfile("full", "full", None),
                sampling_algorithm_version="query-first-balanced-v2",
                histories=(hist_case,),
                queries=(q_case,),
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
                    random_tie_break_digest="0" * 64,
                ),
            )
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            artifact_store = ArtifactStore(art_root)
            launcher = CanonicalLauncher(
                identity=CanonicalRunIdentity("run-v4", "1", "c" * 64, "d" * 64),
                run_store=run_store,
                artifact_store=artifact_store,
                experiment_root=root,
                selections={"locomo_refined": bundle},
                frozen_manifest_sha256="e" * 64,
                job_worker_command=("python", "worker.py"),
                workers=1,
                lease_seconds=30,
            )
            prep = launcher.prepare()
            history_art = art_root / prep.artifacts.history_paths["h-v4"]
            query_art = art_root / prep.artifacts.query_paths["q-v4"]
            _write_json(
                art_root / history_build_path("h-v4"),
                {
                    "key_sessions": {"D1:1": ["D1"]},
                    "key2ids": {"D1:1": ["u1"]},
                    "persisted_units": [
                        {"id": "u1", "content": "I baked a chocolate tart."}
                    ],
                },
            )
            job_file = out_dir / "job.json"
            _write_json(
                job_file,
                {
                    "job": {
                        "kind": "query_eval",
                        "history_id": "h-v4",
                        "query_id": "q-v4",
                    }
                },
            )
            fake_item = SimpleNamespace(
                unit_id="u1", content="I baked a chocolate tart.", score=0.9
            )

            class _FakeHarness:
                def __init__(self, **kwargs):
                    self.sut = SimpleNamespace(
                        search=lambda *a, **kw: SimpleNamespace(
                            result=SimpleNamespace(items=[fake_item]),
                            public_wall_ms=10.0,
                            storage_recall_wall_ms=5.0,
                        )
                    )

            fake_exec = SimpleNamespace(
                protocol_id="locomo-refined-v1.0.0",
                binding={"protocol": "locomo-refined-v1.0.0"},
                answer={"answer": "chocolate tart"},
                answer_raw="chocolate tart",
                judge=SimpleNamespace(
                    score=1.0,
                    passed=True,
                    primary_metric_name="locomo_refined_judge_pass_rate",
                    primary_metric_value=1.0,
                    metadata={},
                ),
                judge_outputs=[],
                cache_status="miss",
                prompt_tokens=10,
                completion_tokens=5,
                upstream_requests=1,
                answer_latency_ms=12.0,
                judge_latency_ms=8.0,
            )
            fake_args = SimpleNamespace(
                history_artifact=str(history_art),
                query_artifact=str(query_art),
                artifact_root=str(art_root),
                output_dir=str(out_dir),
                job_file=str(job_file),
                memory_config=str(root / "mem.json"),
                run_id="run-v4",
                method_fingerprint="c" * 64,
            )
            with (
                patch.dict(os.environ, {"MINI8_CUTOFFS": "50"}, clear=False),
                patch.object(dq_mod, "_load_memory_config", lambda _p: ({}, {})),
                patch.object(dq_mod, "EvalHarness", _FakeHarness),
                patch.object(dq_mod, "ranked_provenance_units", lambda _r: [["u1"]]),
                patch.object(dq_mod, "_build_adapters", lambda *a, **kw: (None, None)),
                patch.object(
                    dq_mod,
                    "TaskProtocolRunner",
                    lambda **kw: SimpleNamespace(execute=lambda *a, **k: fake_exec),
                ),
                patch(
                    "evaluation.control.canonical_launcher.CANONICAL_CUTOFFS",
                    (50,),
                ),
            ):
                rc = dq_mod.query_job(fake_args)
                self.assertEqual(rc, 0)
                written = json.loads(
                    (art_root / query_result_path("q-v4")).read_text(encoding="utf-8")
                )
                self.assertEqual(written["schema_version"], 4)
                self.assertEqual(written["query_id"], "q-v4")
                self.assertEqual(written["history_id"], "h-v4")
                evals = launcher._collect_evaluations()
                self.assertEqual(len(evals), 1)
                self.assertEqual(evals[0].status, "succeeded")
                self.assertEqual(evals[0].retrieval_status, "succeeded")
                self.assertEqual(evals[0].qa_status, "succeeded")
                self.assertEqual(evals[0].protocol_id, "locomo-refined-v1.0.0")

    def test_multi_key_pool_pacing_and_per_key_cooldown_isolation(self) -> None:
        import response_transport as rt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            keys_file = root / "chat_keys.txt"
            keys_file.write_text(
                "# comment\nsk-key-one\n\nsk-key-two\nsk-key-one\n",
                encoding="utf-8",
            )
            env_patch = {
                "MINI8_CACHE_DIR": str(root / "cache"),
                "API_BASE": "http://127.0.0.1:9999/v1",
                "MINI8_PROVIDER_KEYS_FILE": str(keys_file),
                "MINI8_PROVIDER_KEYS": "",
                "API_KEY": "",
                "MINI8_PROVIDER_KEY": "",
                "JUDGE_API_KEY": "",
                "MINI8_LLM_RPM": "6000",
            }
            with patch.dict(os.environ, env_patch, clear=False):
                keys = rt.load_llm_api_keys()
                self.assertEqual(keys, ("sk-key-one", "sk-key-two"))

                k1, s1 = rt.acquire_llm_key_slot()
                k2, s2 = rt.acquire_llm_key_slot()
                self.assertEqual({k1, k2}, {"sk-key-one", "sk-key-two"})
                self.assertNotEqual(s1, s2)

                # Cooldown slot s1 for 60s -> next acquisition must pick key 2 immediately
                rt.admission(delay=60.0, slot_key=s1)
                k3, s3 = rt.acquire_llm_key_slot()
                self.assertEqual(k3, k2)
                self.assertEqual(s3, s2)


if __name__ == "__main__":
    unittest.main()
