# mem_eval_gateway

Standalone provider-facing HTTP Gateway package for LLM, embedding, rerank, and public caller-key relay traffic.

## 模块地图

```text
mem_eval_gateway/
├── __init__.py          Top-level public exports
├── shared.py            Protocol headers, typed errors, canonical JSON, atomic JSON I/O
├── config/
│   ├── validators.py    Primitive field validators, URL/model checks, constants
│   ├── schema.py        Strict schema-3 LLM / schema-1 embedding / manifest dataclasses & parsers
│   ├── loader.py        File loaders, HotReloadWatcher, initialize_runtime & init CLI
│   └── policy.py        Status, config publish, concurrency scaling, drain, cache signature
├── cache/
│   ├── schema.py        SQLite WAL + busy_timeout + PRAGMA user_version (v1/v2 -> v3) & row codecs
│   ├── cache_profiles.py Allowlisted `exact-chat-v1` endpoint-agnostic canonical identity
│   ├── response_cache.py Reader pool, single background writer, sync put, self-heal
│   └── cache_metrics.py Thread-safe counters and required-mode completeness
├── runtime/
│   ├── models.py        KeyState, KeySpec/Record, ForwardResult, RuntimeMetrics, settings
│   ├── lease.py         KeyPool (least-inflight + round-robin + drain) and KeyStateStore
│   ├── admission.py     AdmissionController, RollingRateLimiter (RPM/TPM), joint acquisition
│   ├── cache_bridge.py  Per-request cache plan, hit serving, response validation & write enqueue
│   ├── probes.py        Background quota recovery probing
│   ├── telemetry.py     Structured JSONL AuditLog and /metrics snapshot builders
│   ├── forwarder.py     GatewayRuntime single-shot forwarding and lifecycle orchestration
│   └── server.py        GatewayHTTPServer and GatewayRequestHandler
├── llm_gateway.py       LLM process: model-alias routing & cooldown-only key lifecycle
├── embedding_gateway.py Embedding process: RPM/TPM estimation & 429/auth key lifecycle
├── rerank_gateway.py    Rerank process: query+documents token metering
├── relay_protocol.py    Public relay strict schema, header allowlist, chunked/fixed body reader
└── public_relay.py      Standalone fixed-upstream caller-key HTTPS/HTTP relay (streaming/buffered)
```

## 行为铁律

- **One-shot transparent forwarding**: one local proxy request produces at most one upstream HTTP request (cache hits produce zero upstream requests). Gateway never retries, never inspects prompt text, never infers evaluation stages, and never mutates payloads except schema-3 selected-upstream `model` rewriting.
- **Endpoint-agnostic response cache**: cache identity binds exclusively to the logical model namespace (`logical_model_id` / `cache_namespace` / `canonical_model_id`), never to physical transport URLs (`http://`, `https://`, IP, or port). Physical `upstream_url` is stored strictly in SQLite provenance columns (`schema v3`) and audit rows.
- **SQLite integrity & migrations**: SQLite uses WAL mode, explicit `busy_timeout`, `PRAGMA user_version` for in-place migrations (`v1 -> v3`, `v2 -> v3`), read-only `mode=ro` connections for lookups, and first-writer-wins (`INSERT OR IGNORE`) unless `X-MemEval-Cache-Action: refresh` is requested in writable mode.
- **Immutable process cache config**: cache mode, path, pool sizes, codec, and timeouts are immutable within one running Gateway process; hot reload rejects changes and requires a strictly increasing `revision`.
- **LLM cooldown-only keys**: LLM credentials only enter cooldown on 429, 401/403, 408/425, 5xx, timeout, or transport failure; persisted exhausted/quota states recover to `active` on config load.
- **Zero secret leakage**: API keys, local tokens, caller `Authorization` headers, and prompt bodies never appear in metrics or audit rows.

## 与其他子目录的边界

- **Strict physical isolation**: `mem_eval_gateway` MUST NEVER import `mem_eval`, `mem_eval_workbench`, `evaluation`, `template`, or `local_mini8`.
- Callers communicate with Gateway processes exclusively over HTTP and sealed JSON config/manifest files.
- Tests mirror this package under `tests/unit/mem_eval_gateway/` and `tests/integration/mem_eval_gateway/`, using loopback mock upstreams and temporary files only.
