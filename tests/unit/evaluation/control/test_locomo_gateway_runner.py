from __future__ import annotations

import contextvars
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from template.locomo.runner import (
    LoCoMoQAFactory,
    restore_explicit_baseline_environment,
    run_with_gateways,
    summarize_business_audit,
    summarize_gateway_audit,
    validate_locomo_gateway_config,
)


def gateway_config(
    *,
    llm_stage: str = "extract",
    extractor_attempts: int = 1,
) -> str:
    return f"""
memory_api:
  globals:
    llm_model: glm-5.3
    llm_base_url: http://127.0.0.1:18959/v1
    llm_api_key: mem2-extract
    llm_temperature: 0.01
    llm_max_tokens: 4096
    llm_max_retries: 0
    llm_token_limit_enabled: true
    llm_reasoning_effort: low
    construction_llm_max_attempts: 4
    construction_llm_deadline_seconds: 1800
    construction_llm_attempt_timeout_seconds: 600
    construction_llm_backoff_seconds: [1, 2, 4, 8]
    qa_llm_max_attempts: 6
    qa_llm_deadline_seconds: 1800
    qa_llm_attempt_timeout_seconds: 120
    qa_llm_backoff_seconds: [1, 2, 4, 8]
    query_rewrite_llm_max_attempts: 1
    query_rewrite_llm_deadline_seconds: 60
    query_rewrite_llm_attempt_timeout_seconds: 30
    query_rewrite_llm_backoff_seconds: [0]
    empty_output_max_attempts: 2
    embedding_max_attempts: 4
    embedding_deadline_seconds: 900
    embedding_attempt_timeout_seconds: 300
    embedding_backoff_seconds: [1, 2, 4, 8]
    embedder_model: bge-m3
    embedder_base_url: http://127.0.0.1:18960/v1
    embedder_api_key: mem2-local
    embedder_dim: 1024
    embedder_max_batch: 64
    embedder_send_dimensions: false
    embedder_max_retries: 0
  llm:
    default: {{target: evaluation_llm, params: {{stage: {llm_stage}}}}}
    extract: {{target: evaluation_llm, params: {{stage: extract}}}}
    abstract: {{target: evaluation_llm, params: {{stage: extract}}}}
    associate: {{target: evaluation_llm, params: {{stage: extract}}}}
    classify: {{target: evaluation_llm, params: {{stage: extract}}}}
    dedup: {{target: evaluation_llm, params: {{stage: dedup.single}}}}
    dedup_batch: {{target: evaluation_llm, params: {{stage: dedup.batch}}}}
    merge: {{target: evaluation_llm, params: {{stage: merge}}}}
    rewrite: {{target: evaluation_llm, params: {{stage: query_rewrite}}}}
  embedder:
    default: {{target: evaluation_embedding}}
  extractor:
    default:
      target: llm
      params: {{llm: extract, extractor_max_attempts: {extractor_attempts}}}
  abstractor:
    default:
      target: llm
      params: {{llm: abstract, abstractor_max_attempts: 1}}
  associator:
    default:
      target: llm
      params: {{llm: associate, associator_max_attempts: 1}}
  classifier:
    default:
      target: llm
      params: {{llm: classify, classifier_max_attempts: 1}}
  evolver:
    default:
      target: orchestrating_evaluation
      params:
        dedup_single_llm: dedup
        dedup_batch_llm: dedup_batch
        merge_llm: merge
"""


class GatewayConfigContractTests(unittest.TestCase):
    def test_preflight_returns_explicit_stage_and_retry_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.yml"
            path.write_text(gateway_config(), encoding="utf-8")
            report = validate_locomo_gateway_config(
                path,
                llm_gateway_url="http://127.0.0.1:18959/v1",
                embedding_gateway_url="http://127.0.0.1:18960/v1",
            )

        self.assertEqual(report["llm_stages"]["dedup"], "dedup.single")
        self.assertEqual(report["llm_stages"]["merge"], "merge")
        self.assertEqual(report["llm_stages"]["rewrite"], "query_rewrite")
        self.assertEqual(report["embedding_cache"], "unsupported")
        self.assertEqual(report["operator_attempts"], 1)
        self.assertEqual(report["sdk_retries"], 0)

    def test_wrong_default_stage_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.yml"
            path.write_text(
                gateway_config(llm_stage="answer"),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "llm.default.params.stage"):
                validate_locomo_gateway_config(
                    path,
                    llm_gateway_url="http://127.0.0.1:18959/v1",
                    embedding_gateway_url="http://127.0.0.1:18960/v1",
                )

    def test_operator_hidden_retry_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.yml"
            path.write_text(
                gateway_config(extractor_attempts=3),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                ValueError,
                "extractor.default.params.extractor_max_attempts",
            ):
                validate_locomo_gateway_config(
                    path,
                    llm_gateway_url="http://127.0.0.1:18959/v1",
                    embedding_gateway_url="http://127.0.0.1:18960/v1",
                )

    def test_qa_factory_ignores_direct_provider_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.yml"
            path.write_text(gateway_config(), encoding="utf-8")
            factory = LoCoMoQAFactory(
                config_path=path,
                phase_getter=lambda: "generate",
            )
            facade = factory(
                model_name="ignored-model",
                base_url="http://provider.invalid/v1",
                api_key="must-not-be-used",
            )

        self.assertEqual(facade._answer.stage.value, "answer")
        self.assertEqual(facade._judge.stage.value, "judge")
        self.assertEqual(facade._answer._base_url, "http://127.0.0.1:18959/v1")
        self.assertEqual(facade._answer._api_key, "mem2-extract")


class _FakeRuntime:
    def __init__(self, root: Path) -> None:
        self.settings = SimpleNamespace(
            llm_port=18959,
            embedding_port=18960,
            llm_gateway_url="http://127.0.0.1:18959",
            embedding_gateway_url="http://127.0.0.1:18960",
            llm_concurrency=20,
            embedding_concurrency=128,
            llm_model="glm-5.3",
            embedding_model="bge-m3",
            cache_mode="read-write-required",
            cache_path=str(root / "cache.sqlite3"),
        )
        self.started = False
        self.stopped = False
        self.summary_path: Path | None = None

    def start(self) -> None:
        self.started = True

    def collect_metrics(self):
        return {"llm": {"requests": 1}, "embedding": {"requests": 1}}

    def stop(self) -> None:
        self.stopped = True

    def write_summary(self, path: str | Path) -> None:
        self.summary_path = Path(path)
        self.summary_path.write_text("{}\n", encoding="utf-8")


class GatewayRunnerContractTests(unittest.TestCase):
    def test_explicit_environment_restores_dotenv_overridden_runner_fields(self) -> None:
        base = SimpleNamespace(
            RESUME=True,
            SKIP_WRITE=True,
            MAX_QA=2,
            CUTOFFS=[10, 20, 50, 200],
            EXTRACT_REASONING_EFFORT="high",
        )
        with patch.dict(os.environ, {}, clear=False):
            restore_explicit_baseline_environment(
                base,
                {
                    "RESUME": "0",
                    "SKIP_WRITE": "0",
                    "MAX_QA": "1",
                    "CUTOFFS": "10",
                    "EXTRACT_REASONING_EFFORT": "low",
                },
            )

        self.assertFalse(base.RESUME)
        self.assertFalse(base.SKIP_WRITE)
        self.assertEqual(base.MAX_QA, 1)
        self.assertEqual(base.CUTOFFS, [10])
        self.assertEqual(base.EXTRACT_REASONING_EFFORT, "low")

    def test_runner_restores_base_factory_and_writes_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = root / "run"
            run_dir.mkdir()
            config_path = root / "config.yml"
            config_path.write_text(gateway_config(), encoding="utf-8")
            run_meta = run_dir / "run_meta.json"
            run_meta.write_text(
                json.dumps({"effective": {"CONCURRENCY": 10}}),
                encoding="utf-8",
            )
            original_factory = object()
            phase = contextvars.ContextVar("phase", default=None)
            conv = contextvars.ContextVar("conv", default=None)

            class FakeBase:
                _out_dir = str(run_dir)
                OpenAILLM = original_factory
                _current_phase_ctx = phase
                _current_conv_ctx = conv
                _PHASE_FIELDS = ("generate", "validate")
                _metrics_lock = threading.Lock()
                phase_metrics = {}
                CONCURRENCY = 10

                @staticmethod
                def _new_block():
                    return {
                        name: [0, 0.0, 0, 0, 0]
                        for name in ("add_mem", "search", "generate", "validate")
                    }

                @classmethod
                def main(cls):
                    factory = cls.OpenAILLM
                    facade = factory(
                        model_name="glm-5.3",
                        base_url="http://provider.invalid/v1",
                        api_key="provider-secret",
                    )
                    phase.set("generate")
                    conv.set(0)
                    cls.phase_metrics[0] = cls._new_block()
                    cls.phase_metrics[0]["generate"][2] += 11
                    with (run_dir / "model_access_api_audit.jsonl").open(
                        "a", encoding="utf-8"
                    ) as handle:
                        handle.write(
                            json.dumps(
                                {
                                    "event": "model_call_attempt",
                                    "stage": "answer",
                                    "cache_status": "bypass",
                                }
                            )
                            + "\n"
                        )
                    return 0 if facade is not None else 1

            runtime = _FakeRuntime(root)
            exit_code = run_with_gateways(
                FakeBase,
                config_path=config_path,
                runtime=runtime,
            )

            self.assertEqual(exit_code, 0)
            self.assertIs(FakeBase.OpenAILLM, original_factory)
            self.assertTrue(runtime.started)
            self.assertTrue(runtime.stopped)
            self.assertIsNotNone(runtime.summary_path)
            metadata = json.loads(run_meta.read_text(encoding="utf-8"))
            self.assertEqual(metadata["gateway"]["conversation_concurrency"], 10)
            self.assertEqual(metadata["gateway"]["llm_global_concurrency"], 20)
            self.assertEqual(
                metadata["gateway"]["business_audit"]["stages"]["answer"],
                1,
            )

    def test_business_audit_summary_has_no_payload_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "audit.jsonl"
            path.write_text(
                '{"event":"model_call_attempt","stage":"extract","cache_status":"miss"}\n'
                '{"event":"model_call_attempt","stage":"extract","cache_status":"hit","failure_class":"content_policy_rejected"}\n'
                '{"event":"content_policy_rejected","stage":"extract"}\n',
                encoding="utf-8",
            )
            summary = summarize_business_audit(path)

        self.assertEqual(summary["stages"], {"extract": 2})
        self.assertEqual(summary["rows"], 3)
        self.assertEqual(summary["business_attempts"], 2)
        self.assertEqual(
            summary["errors"], {"content_policy_rejected": 1}
        )
        self.assertEqual(
            summary["stage_cache_status"]["extract"],
            {"hit": 1, "miss": 1},
        )
        self.assertEqual(summary["cache_status"], {"hit": 1, "miss": 1})

    def test_gateway_audit_aggregates_stage_tokens_latency_and_cache_savings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "llm_gateway_audit.jsonl"
            rows = [
                {
                    "event": "proxy_request",
                    "stage": "memory_build",
                    "cache_status": "miss",
                    "admission_wait_ms": 2.0,
                    "upstream_elapsed_ms": 100.0,
                    "usage": {
                        "prompt_tokens": 60,
                        "completion_tokens": 40,
                        "total_tokens": 100,
                    },
                },
                {
                    "event": "proxy_cache_hit",
                    "stage": "answer",
                    "cache_status": "hit",
                    "admission_wait_ms": 0.0,
                    "upstream_elapsed_ms": 0.0,
                    "usage": {
                        "prompt_tokens": 20,
                        "completion_tokens": 10,
                        "total_tokens": 30,
                    },
                },
                {
                    "event": "proxy_request",
                    "stage": "judge",
                    "cache_status": "miss",
                    "admission_wait_ms": 1.0,
                    "upstream_elapsed_ms": 50.0,
                    "usage": {
                        "prompt_tokens": 15,
                        "completion_tokens": 5,
                        "total_tokens": 20,
                    },
                },
            ]
            path.write_text(
                "".join(json.dumps(row) + "\n" for row in rows),
                encoding="utf-8",
            )
            summary = summarize_gateway_audit(path)

        self.assertEqual(
            summary["phases"]["memory_build"]["upstream_usage"][
                "total_tokens"
            ],
            100,
        )
        self.assertEqual(
            summary["phases"]["memory_qa"]["logical_usage"]["total_tokens"],
            50,
        )
        self.assertEqual(
            summary["phases"]["memory_qa"]["cache_saved_tokens"],
            30,
        )
        self.assertEqual(
            summary["stages"]["memory_build"]["end_to_end_latency_ms"][
                "p95_ms"
            ],
            102.0,
        )


if __name__ == "__main__":
    unittest.main()
