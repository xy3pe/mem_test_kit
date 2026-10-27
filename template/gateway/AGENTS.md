# Mem2 Gateway

`gateway/` is the provider-facing process boundary for LLM and embedding requests. It owns local
authentication, admission, key lifecycle, one transparent upstream forward, and operational state.

## Boundaries

- Do not import `evaluation`, benchmark, metrics, SUT, prompts, or stage definitions.
- Do not read prompt text, infer a stage, rewrite payloads, inject model parameters, or retry.
- One local business request produces at most one upstream request. A transport failure is returned
  to the business layer for its next attempt.
- Upstream status and response body are returned unchanged. Gateway-added headers only describe cache,
  key, admission, elapsed time, and scheduler decisions.
- LLM and embedding processes have independent config, key pool, limiter, state, metrics, logs, and
  drain lifecycle.
- API keys, local tokens, prompt bodies, and response bodies never enter audit rows or metrics.
- Hot reload accepts only each provider's own config file and a strictly increasing revision.
- Response cache is opt-in through an allowlisted business-supplied profile header: `extract-v1`,
  `dedup-single-v1`, or `dedup-batch-v1`. Lookup happens before admission and key selection, and only a
  complete canonical cache key can hit.
- Gateway never derives a cache profile from prompt content. UUID normalization is limited to profile-
  declared structural markers in user messages; upstream always receives the original payload bytes.
- Cache mode, path, reader/writer pool, codec, and timeout settings are immutable in one Gateway
  process. Change them only by draining and restarting with a new sealed runtime config.

## Files

| File | Responsibility |
| --- | --- |
| `shared.py` | HTTP headers, typed errors, timeout/quota parsing, atomic JSON, safe response headers |
| `config.py` | strict provider schemas, manifest loader/generator, hot-reload watcher |
| `runtime.py` | key pool, leases, admission, rolling rate windows, state, metrics, forwarding, HTTP base |
| `llm_gateway.py` | LLM route and 429/quota/auth lifecycle |
| `embedding_gateway.py` | embedding route, RPM/TPM estimation, 429/auth lifecycle |
| `cache_profiles.py` | allowlisted cache profile canonical key, response contract and derived hashes |
| `uuid_normalization.py` | profile-declared structural UUID normalization and per-request restoration |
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

Cache tests must prove hit skips key/limiter/upstream, miss forwards once, UUIDs restore to the current
request, SQLite survives restart, concurrent duplicate writes are first-wins, and required-mode
completeness fails closed on pending/drop/error.
