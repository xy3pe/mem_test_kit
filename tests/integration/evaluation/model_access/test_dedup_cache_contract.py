from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from jiuwen_memory.common.type_def import (
    DedupDecision,
    MemoryUnit,
    Segment,
)

from template.evaluation.model_access.common_call import CallPolicy
from template.evaluation.model_access.evolver_adapter import (
    EvaluationEvolver,
    StageRoutingLLM,
)
from template.evaluation.model_access.llm_adapter import LLMAdapter
from template.evaluation.model_access.llm_stage import LLMStage
from template.gateway.config import load_llm_config
from template.gateway.llm_gateway import LLMGatewayRuntime, create_server
from tests.integration.gateway.support import FakeUpstream


CANDIDATE_A = "11111111-1111-4111-8111-111111111111"
CANDIDATE_B = "22222222-2222-4222-8222-222222222222"
CANDIDATE_C = "33333333-3333-4333-8333-333333333333"
CANDIDATE_D = "44444444-4444-4444-8444-444444444444"
CANDIDATE_E = "55555555-5555-4555-8555-555555555555"
CANDIDATE_F = "66666666-6666-4666-8666-666666666666"
CANDIDATE_G = "77777777-7777-4777-8777-777777777777"
CANDIDATE_H = "88888888-8888-4888-8888-888888888888"
EXISTING_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
EXISTING_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
EXISTING_C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
EXISTING_D = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
EXISTING_E = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
EXISTING_F = "ffffffff-ffff-4fff-8fff-ffffffffffff"
EXISTING_G = "12121212-1212-4212-8212-121212121212"
MODEL = "dedup-test-model"


def gateway_config(
    root: Path,
    *,
    upstream_url: str,
    mode: str = "read-write",
) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "revision": 1,
        "model_routes": {MODEL: MODEL},
        "upstreams": [
            {
                "id": "primary",
                "url": f"{upstream_url}/chat/completions",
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
        "cache_mode": mode,
        "cache_path": str(root / "cache/llm-response.sqlite3"),
        "cache_reader_connections": 2,
        "cache_writer_queue_size": 128,
        "cache_zlib_level": 3,
        "cache_busy_timeout_ms": 5000,
        "cache_write_wait_seconds": 5,
    }


def chat_response(assistant_content: str) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {"content": assistant_content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    }


def memory(identifier: str, content: str) -> MemoryUnit:
    return MemoryUnit(
        id=identifier,
        segments=[Segment(content=content)],
    )


class DedupCacheContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "runtime/llm-gateway.json"
        self.config_path.parent.mkdir(parents=True)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.config_path.write_text(
            json.dumps(
                gateway_config(self.root, upstream_url=self.upstream.url)
            ),
            encoding="utf-8",
        )
        self.audit_path = self.root / "runtime/llm-audit.jsonl"
        self.runtime = LLMGatewayRuntime(
            local_tokens=["mem2-extract"],
            config_path=self.config_path,
            state_file=self.root / "runtime/llm-state.json",
            audit_jsonl=self.audit_path,
            loader=load_llm_config,
            default_timeout_seconds=5,
            watcher_interval_seconds=0.02,
        )
        self.server = create_server(self.runtime)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop_gateway)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}/v1"

    def stop_gateway(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.close()

    def adapter(self, stage: LLMStage) -> LLMAdapter:
        return LLMAdapter(
            stage=stage,
            model=MODEL,
            base_url=self.endpoint,
            api_key="mem2-extract",
            policy=CallPolicy(
                max_attempts=1,
                deadline_seconds=5,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=1,
                backoff_seconds=(0.0,),
            ),
            default_temperature=0.0,
            token_limit_enabled=False,
            reasoning_effort="high",
            audit_file=self.root / "samples/attempt/api_audit.jsonl",
        )

    def evolver(
        self,
        *,
        single: LLMAdapter | None = None,
        batch: LLMAdapter | None = None,
    ) -> EvaluationEvolver:
        single = single or self.adapter(LLMStage.DEDUP_SINGLE)
        batch = batch or self.adapter(LLMStage.DEDUP_BATCH)
        merge = self.adapter(LLMStage.MERGE)
        evolver = object.__new__(EvaluationEvolver)
        evolver._dedup_single_stage_llm = single
        evolver._dedup_batch_stage_llm = batch
        evolver._merge_stage_llm = merge
        evolver._llm = StageRoutingLLM(single, batch, merge)
        evolver._dedup_high_similarity = 0.9
        return evolver

    def wait_cache_idle(self) -> None:
        for _ in range(500):
            cache = self.runtime.snapshot()["cache"]
            if cache["pending_writes"] == 0 and cache["balanced"]:
                return
            time.sleep(0.01)
        self.fail(f"cache writer did not drain: {self.runtime.snapshot()['cache']}")

    def cache_statuses(self) -> list[str]:
        rows = [
            json.loads(line)
            for line in self.audit_path.read_text(encoding="utf-8").splitlines()
        ]
        return [
            row["cache_status"]
            for row in rows
            if row["event"] in {"proxy_request", "proxy_cache_hit"}
        ]

    def test_real_batch_prompt_hits_on_uuid_change_and_restores_candidate_id(self) -> None:
        first_items = [
            (memory(CANDIDATE_A, "Alice likes green tea."), [(memory(EXISTING_A, "Alice likes tea."), 0.84)]),
            (memory(CANDIDATE_B, "Alice moved from Paris to Berlin."), [(memory(EXISTING_B, "Alice lives in Paris."), 0.91)]),
            (memory(CANDIDATE_C, "Ben owns a red bicycle."), [(memory(EXISTING_C, "Ben owns a red bicycle."), 0.99)]),
            (memory(CANDIDATE_D, "Carol is learning cello."), []),
        ]
        second_items = [
            (memory(CANDIDATE_E, "Alice likes green tea."), [(memory(EXISTING_E, "Alice likes tea."), 0.84)]),
            (memory(CANDIDATE_F, "Alice moved from Paris to Berlin."), [(memory(EXISTING_F, "Alice lives in Paris."), 0.91)]),
            (memory(CANDIDATE_G, "Ben owns a red bicycle."), [(memory(EXISTING_G, "Ben owns a red bicycle."), 0.99)]),
            (memory(CANDIDATE_H, "Carol is learning cello."), []),
        ]
        decisions = ("update", "supersede", "noop", "add")
        content = json.dumps(
            [
                {
                    "candidate_id": candidate.id,
                    "decision": decision,
                    "reason": f"real {decision} decision",
                }
                for candidate, decision in zip(
                    (item[0] for item in first_items), decisions
                )
            ]
        )
        self.upstream.reply(200, chat_response(content))

        first = self.evolver()._llm_dedup_decide_batch(first_items)
        self.assertEqual(
            list(first.values()),
            [
                DedupDecision.UPDATE,
                DedupDecision.SUPERSEDE,
                DedupDecision.NOOP,
                DedupDecision.ADD,
            ],
        )
        self.wait_cache_idle()

        second = self.evolver()._llm_dedup_decide_batch(second_items)
        self.assertEqual(
            list(second.values()),
            [
                DedupDecision.UPDATE,
                DedupDecision.SUPERSEDE,
                DedupDecision.NOOP,
                DedupDecision.ADD,
            ],
        )
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.cache_statuses(), ["miss", "hit"])

        forwarded = json.loads(self.upstream.requests[0]["body"])
        self.assertNotIn("X-Mem2-Cache-Profile", self.upstream.requests[0]["headers"])
        self.assertIn(CANDIDATE_A, forwarded["messages"][1]["content"])

    def test_real_batch_invalid_decision_is_not_cached(self) -> None:
        first_items = [
            (memory(CANDIDATE_A, "Alice likes green tea."), [(memory(EXISTING_A, "Alice likes tea."), 0.84)])
        ]
        second_items = [
            (memory(CANDIDATE_A, "Alice likes green tea."), [(memory(EXISTING_A, "Alice likes tea."), 0.84)])
        ]
        content = json.dumps(
            [{"candidate_id": CANDIDATE_A, "decision": "merge", "reason": "invalid"}]
        )
        self.upstream.reply(200, chat_response(content))

        first = self.evolver()._llm_dedup_decide_batch(first_items)
        second = self.evolver()._llm_dedup_decide_batch(second_items)
        self.assertEqual(first[CANDIDATE_A], DedupDecision.ADD)
        self.assertEqual(second[CANDIDATE_A], DedupDecision.ADD)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.cache_statuses(), ["miss", "miss"])
        self.assertEqual(self.runtime.snapshot()["cache"]["write_eligible"], 0)

    def test_real_batch_dedup_capture_records_complete_io(self) -> None:
        items = [
            (
                memory(CANDIDATE_A, "Alice likes green tea."),
                [(memory(EXISTING_A, "Alice likes tea."), 0.84)],
            )
        ]
        content = json.dumps(
            [
                {
                    "candidate_id": CANDIDATE_A,
                    "decision": "update",
                    "reason": "The candidate is more specific.",
                }
            ]
        )
        response = chat_response(content)
        self.upstream.reply(200, response)

        with patch.dict(
            os.environ,
            {
                "MODEL_IO_CAPTURE_ENABLED": "true",
                "MODEL_IO_CAPTURE_STAGES": "dedup.batch",
                "MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE": "1",
                "MODEL_IO_CAPTURE_MAX_CASE_BYTES": "262144",
            },
            clear=False,
        ):
            decisions = self.evolver()._llm_dedup_decide_batch(items)

        self.assertEqual(decisions[CANDIDATE_A], DedupDecision.UPDATE)
        capture_path = (
            self.root
            / "samples/attempt/diagnostics/model_io_capture.jsonl"
        )
        self.assertTrue(capture_path.is_file())
        rows = [
            json.loads(line)
            for line in capture_path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(rows), 1)
        captured = rows[0]
        self.assertEqual(captured["event"], "model_io_capture")
        self.assertEqual(captured["stage"], "dedup.batch")
        self.assertEqual(captured["protocol_issue"], "")
        self.assertEqual(captured["assistant_content"], content)
        self.assertEqual(json.loads(captured["response_body"]), response)
        self.assertEqual(captured["request"]["model"], MODEL)
        self.assertEqual(captured["request"]["reasoning_effort"], "high")
        self.assertTrue(captured["request_sha256"])
        self.assertTrue(captured["output_sha256"])

        audit_rows = [
            json.loads(line)
            for line in (
                self.root / "samples/attempt/api_audit.jsonl"
            ).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(audit_rows[0]["io_capture_status"], "captured")

    def test_real_single_prompt_hits_on_uuid_change(self) -> None:
        candidate_a = memory(CANDIDATE_A, "Alice likes green tea.")
        existing_a = memory(EXISTING_A, "Alice likes tea.")
        candidate_b = memory(CANDIDATE_B, "Alice likes green tea.")
        existing_b = memory(EXISTING_B, "Alice likes tea.")
        self.upstream.reply(
            200,
            chat_response(
                json.dumps(
                    {
                        "decision": "update",
                        "reason": "The candidate adds a specific tea preference.",
                    }
                )
            ),
        )

        first = self.evolver()._llm_dedup_decide(
            candidate_a,
            [(existing_a, 0.84)],
        )
        self.assertEqual(first, DedupDecision.UPDATE)
        self.wait_cache_idle()

        second = self.evolver()._llm_dedup_decide(
            candidate_b,
            [(existing_b, 0.84)],
        )
        self.assertEqual(second, DedupDecision.UPDATE)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.cache_statuses(), ["miss", "hit"])


if __name__ == "__main__":
    unittest.main()
