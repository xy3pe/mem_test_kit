# Mem2 Gateway

`gateway/` is the provider-facing process boundary for LLM, embedding, and rerank requests. It owns
authentication, admission, key lifecycle, one transparent upstream forward, and operational state.

## Boundaries

- Do not import `evaluation`, benchmark, metrics, SUT, prompts, or stage definitions.
- Do not read prompt text, infer a stage, rewrite payloads, inject model parameters, or retry.
- One local business request produces at most one upstream request. A transport failure is returned
  to the business layer for its next attempt.
- Upstream status and response body are returned unchanged. Gateway-added headers only describe cache,
  key, admission, elapsed time, and scheduler decisions.
- LLM, embedding, and rerank processes have independent config, key pool, limiter, state, metrics,
  logs, and drain lifecycle.
- API keys, local tokens, and prompt bodies never enter audit rows or metrics. Successful response
  bodies remain excluded; non-2xx upstream response bodies are recorded verbatim in
  `upstream_error_body` to support failure diagnosis.
- Hot reload accepts only each provider's own config file and a strictly increasing revision.
- LLM keys are cooldown-only. Timeouts, transport errors, 401/403, 408/425/429, and all 5xx
  Persisted `quota_exceeded`, `probing`, or `exhausted` LLM states are recovered when config is applied.
- LLM schema 3 explicitly maps request model aliases to canonical model IDs. Each credential binds one
  key to one upstream and declares its own `max_inflight`; each upstream declares provider model,
  canonical model, and request timeout. After selection, only request `model` is rewritten to the
  selected upstream model. Cache identity uses canonical model plus the canonical request.
- LLM request routing is key-centric after model alias validation. A request may use only credentials whose
  upstream has the selected canonical model, and still produces at most one upstream request.
- The top-level LLM `request_timeout_seconds` is the hard Gateway cap. The selected upstream budget is
  `min(remaining request budget, upstream.request_timeout_seconds)`.
- Response cache is opt-in through the single allowlisted business-supplied profile header
  `exact-chat-v1`, with explicit cache action header `X-Mem2-Cache-Action: default | bypass | refresh`
  (unknown actions fail closed with 400; `refresh` skips lookup and overwrites with `INSERT OR REPLACE`
  in writable modes, or downgrades to bypass in `read-only` mode). Lookup happens before admission and
  key selection, and only a complete canonical cache key can hit. Gateway echoes `X-Mem2-Cache-Action`
  and opaque `X-Mem2-Cache-Key-Sha256` on cacheable responses, and records row provenance
  (`upstream_id`, `provider_model`, `orig_upstream_elapsed_ms`) in SQLite schema v2.
- Multiple distinct `provider_model` values may map to one `canonical_model_id` only when explicitly
  declared in `equivalent_provider_models` in `llm` Gateway config; undeclared sharing fails closed.
- Gateway never derives a cache profile from prompt content and never rewrites user messages. The
  only request mutation is the explicit selected-upstream `model` rewrite in LLM schema 3.
- Cache write rejections (`CacheResponseInvalid`) are recorded on `proxy_request` audit rows via
  `cache_write_rejected` instead of being silently dropped.
- Cache mode, path, reader/writer pool, codec, and timeout settings are immutable in one Gateway
  process. Change them only by draining and restarting with a new sealed runtime config.

## Files

| File | Responsibility |
| --- | --- |
| `shared.py` | HTTP headers, typed errors, timeout/quota parsing, atomic JSON, safe response headers |
| `config.py` | strict provider schemas, manifest loader/generator, hot-reload watcher |
| `runtime.py` | key pool, leases, admission, rolling rate windows, state, metrics, forwarding, HTTP base |
| `llm_gateway.py` | LLM route and cooldown-only key lifecycle |
| `embedding_gateway.py` | embedding route, RPM/TPM estimation, 429/auth lifecycle |
| `rerank_gateway.py` | rerank route and JSON-input RPM/TPM estimation |
| `cache_profiles.py` | allowlisted `exact-chat-v1` canonical key, response validation and derived hashes |
| `response_cache.py` | SQLite/WAL response store, reader pool, single writer, queue drain |
| `cache_metrics.py` | hit/miss/write/drop/error counters and required-mode completeness |

## Tests

Run with the root `uv_test` environment:

```bash
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
```

Unit tests use temporary files and fake clocks. Integration tests use loopback mock upstreams and fake
credentials; they must never contact a real provider or modify a run.

Cache tests must prove hit skips key/limiter/upstream, miss forwards once, cached responses return
untouched, SQLite survives restart, concurrent duplicate writes are first-wins, invalid responses
record `cache_write_rejected`, unknown profiles fail closed with 400, and required-mode completeness
fails closed on pending/drop/error.
