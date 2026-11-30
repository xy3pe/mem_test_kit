"""Integration tests for Agent Memory/Competitor report ingestion, CachedEmbeddingProxy, and daily orchestrator."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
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
    build_execution_plan,
    rebuild_reports_in_date_dir,
    run_daily_suite,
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

                    events = [
                        json.loads(line)
                        for line in event_log.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    self.assertEqual(len(events), 3)
                    self.assertEqual(events[0]["phase"], "history_build")
                    self.assertEqual(events[0]["hits"], 0)
                    self.assertEqual(events[1]["phase"], "retrieval")
                    self.assertEqual(events[1]["query_id"], "q-1")
                    self.assertEqual(events[1]["hits"], 1)
                    self.assertEqual(events[2]["hits"], 2)
                    self.assertEqual(events[2]["upstream"], 0)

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

            # Rebuild full date directory index offline
            rebuilt = rebuild_reports_in_date_dir(date_dir)
            self.assertEqual(rebuilt["rebuilt"], 2)
            idx_json = json.loads(
                (date_dir / "daily-suite-index.json").read_text(encoding="utf-8")
            )
            self.assertEqual(idx_json["target_count"], 2)
            self.assertEqual(idx_json["succeeded_targets"], 2)
            self.assertTrue((date_dir / "daily-suite-index.md").is_file())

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

            def fake_exec(cmd, cwd, env):
                cmd_list = [str(c) for c in cmd]
                invocations.append(cmd_list)
                # Fail only the first target's `run` step, succeed all others
                if "agent_memory__baseline_top50" in cmd_list and "run" in cmd_list:
                    return 1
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


if __name__ == "__main__":
    unittest.main()
