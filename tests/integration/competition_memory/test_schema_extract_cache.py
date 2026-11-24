from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import httpx

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.llm.base import LLM
from jiuwen_memory.common.type_def import (
    ChatMessage,
    MemoryTier,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.construction.entity_schema import EntitySchemaCatalog
from template.gateway.config import load_llm_config
from template.gateway.llm_gateway import LLMGatewayRuntime, create_server
from tests.integration.gateway.support import FakeUpstream


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "infra/competition_schema_cache"


def _load_overlay_module(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load overlay module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


EntitySchemaExtractor = None
_ORIGINAL_OVERLAY_MODULES: dict[str, object | None] = {}


def setUpModule() -> None:
    global EntitySchemaExtractor
    module_names = (
        "jiuwen_memory.construction.extractor_impl.llm_extractor",
        "jiuwen_memory.construction.extractor_impl.entity_schema_extractor",
    )
    for module_name in module_names:
        _ORIGINAL_OVERLAY_MODULES[module_name] = sys.modules.get(module_name)
    _load_overlay_module(module_names[0], OVERLAY / "llm_extractor.py")
    schema_extractor_module = _load_overlay_module(
        module_names[1],
        OVERLAY / "entity_schema_extractor.py",
    )
    EntitySchemaExtractor = schema_extractor_module.EntitySchemaExtractor


def tearDownModule() -> None:
    for module_name, original in _ORIGINAL_OVERLAY_MODULES.items():
        if original is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = original


def _catalog() -> EntitySchemaCatalog:
    return EntitySchemaCatalog.from_data(
        [
            {
                "entity_type": "person",
                "dynamic_property": {
                    "default_property": {"desc": "fallback"},
                    "occupation": {"desc": "job"},
                },
            }
        ]
    )


def _source(unit_id: str) -> MemoryUnit:
    return MemoryUnit(
        id=unit_id,
        scope=Scope(org="competition", user="schema-cache-simulation"),
        tier=MemoryTier.EPISODIC,
        segments=[Segment(content="speaker=Alice: I became an engineer.")],
        temporal=Temporal(),
    )


def _property_response(source_id: str) -> str:
    return json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "occupation",
                            "value": "Alice is an engineer",
                            "time": "",
                            "source_unit_ids": [source_id],
                        }
                    ],
                }
            ]
        },
        separators=(",", ":"),
    )


def _chat_completion(content: str) -> bytes:
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
        separators=(",", ":"),
    ).encode()


class _GatewayLLM(LLM):
    def __init__(self, gateway_url: str) -> None:
        self._gateway_url = gateway_url
        self.calls: list[dict[str, Any]] = []

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def health(self) -> None:
        return None

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        extra_headers = options.get("extra_headers")
        headers = {
            "Authorization": "Bearer mem2-extract",
            "X-Mem2-Request-Timeout-Ms": "5000",
        }
        if isinstance(extra_headers, dict):
            headers.update(extra_headers)
        payload = {
            "model": "GLM-test",
            "messages": [
                {"role": message.role, "content": message.content}
                for message in messages
            ],
            "temperature": float(options.get("temperature", 0.0)),
        }
        if options.get("max_tokens") is not None:
            payload["max_tokens"] = int(options["max_tokens"])
        self.calls.append(
            {
                "cache_profile": headers.get("X-Mem2-Cache-Profile", ""),
                "payload": payload,
            }
        )
        response = httpx.post(
            self._gateway_url,
            json=payload,
            headers=headers,
            timeout=6,
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]


class _SelectionLLM(_GatewayLLM):
    def __init__(self) -> None:
        super().__init__("")
        self.options: list[dict[str, object]] = []

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        del messages
        self.options.append(options)
        return json.dumps({"selected_entities": []})


class SchemaExtractionCacheSimulationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "runtime/llm-gateway.json"
        self.config_path.parent.mkdir(parents=True)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.runtime = None
        self.server = None
        self.thread = None

    def start_gateway(self) -> None:
        self.config_path.write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "revision": 1,
                    "model_routes": {"GLM-test": "schema-model-v1"},
                    "upstreams": [
                        {
                            "id": "primary",
                            "url": f"{self.upstream.url}/chat/completions",
                            "model": "GLM-test",
                            "canonical_model_id": "schema-model-v1",
                            "request_timeout_seconds": 60,
                        }
                    ],
                    "credentials": [
                        {
                            "id": "key-a",
                            "api_key": "key-a",
                            "upstream_id": "primary",
                            "max_inflight": 10,
                        }
                    ],
                    "max_upstream_concurrency": 20,
                    "rpm_limit": 60,
                    "rate_limit_cooldown_seconds": 60,
                    "request_timeout_seconds": 60,
                    "quota_reset_time": "00:00",
                    "quota_reset_timezone": "Asia/Shanghai",
                    "quota_fallback_probe_interval_seconds": 3600,
                    "cache_mode": "read-write",
                    "cache_path": str(
                        self.root / "cache/schema-extract-v1/cache.sqlite3"
                    ),
                    "cache_reader_connections": 2,
                    "cache_writer_queue_size": 2048,
                    "cache_zlib_level": 3,
                    "cache_busy_timeout_ms": 5000,
                    "cache_write_wait_seconds": 5,
                }
            ),
            encoding="utf-8",
        )
        self.runtime = LLMGatewayRuntime(
            local_tokens=["mem2-extract"],
            config_path=self.config_path,
            state_file=self.root / "runtime/llm-state.json",
            audit_jsonl=self.root / "runtime/llm-audit.jsonl",
            loader=load_llm_config,
            default_timeout_seconds=5,
            watcher_interval_seconds=0.02,
        )
        self.server = create_server(self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)
        if self.runtime is not None:
            self.runtime.close()

    def wait_cache_idle(self) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cache = self.runtime.snapshot()["cache"]
            if cache["pending_writes"] == 0 and cache["balanced"]:
                return
            time.sleep(0.01)
        self.fail(f"cache writer did not drain: {self.runtime.snapshot()['cache']}")

    def test_property_extraction_cache_hit_restores_current_uuid(self) -> None:
        self.start_gateway()
        self.upstream.reply(200, raw_body=_chat_completion(_property_response(UUID_A)))
        llm = _GatewayLLM(
            f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions"
        )
        extractor = EntitySchemaExtractor(
            llm=llm,
            schema=_catalog(),
            validation_attempts=1,
            retry_max_retries=1,
        )

        first = extractor.extract([_source(UUID_A)])
        self.wait_cache_idle()
        second = extractor.extract([_source(UUID_B)])

        self.assertEqual(first[0].provenance, [UUID_A])
        self.assertEqual(second[0].provenance, [UUID_B])
        self.assertEqual(
            [call["cache_profile"] for call in llm.calls],
            ["schema-extract-v1", "schema-extract-v1"],
        )
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(
            self.runtime.snapshot()["cache"]["hits"],
            1,
        )

    def test_schema_selection_does_not_send_cache_profile(self) -> None:
        llm = _SelectionLLM()
        extractor = EntitySchemaExtractor(
            llm=llm,
            schema=_catalog(),
            enable_schema_selection=True,
            validation_attempts=1,
            retry_max_retries=1,
        )

        self.assertEqual(extractor.extract([_source(UUID_A)]), [])
        self.assertEqual(len(llm.options), 1)
        self.assertNotIn("extra_headers", llm.options[0])


if __name__ == "__main__":
    unittest.main()
