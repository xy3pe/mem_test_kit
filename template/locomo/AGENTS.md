# LoCoMo Gateway Integration

This directory is an overlay for the remote repository's `locomo/` directory. It owns the LoCoMo
runner, the LoCoMo-specific Gateway lifecycle, and the isolated full-chain simulation.

## Boundaries

- Do not edit `locomo/test_locomo_v5.py`, its query-rewrite wrapper, or its no-thinking wrapper.
- The Gateway runner may replace only the base runner's Answer/Judge model construction in memory.
- Stage selection is explicit in YAML. Never infer stage from a prompt.
- LoCoMo conversation concurrency and Gateway upstream concurrency are independent settings.
- The formal LoCoMo cache path is separate from LongMemEval and is never deleted automatically.
- Full-chain simulation ignores an external cache path and uses a run-local cache; both are retained.
- Simulation and formal results use separate run directories and explicit `RUN_TAG`/`SCOPE_TAG`.
- Secrets are read from mode `0600` files supplied through environment variables. Do not write keys
  to YAML, command-line arguments, metadata, logs, tests, or documentation.

## Files

| File | Responsibility |
| --- | --- |
| `gateway_runtime.py` | Prepare, start, health-check, measure, drain, and stop exactly two local Gateways |
| `runner.py` | Validate stage/retry wiring, compose Answer/Judge adapters, and retain audit evidence |
| `cache_probe.py` | Replay the captured extraction request and require a zero-upstream warm hit |
| `test_locomo_gateway_v1.py` | Preserve the baseline runner and replace its Answer/Judge constructor |
| `config.locomo_gateway.yml` | Baseline LoCoMo method with evaluation model/environment wiring |
| `gateway_simulation.py` | Preflight and isolated full-chain cold/warm probes with a run-local cache |

## Verification

The end-to-end target is an isolated conversation 0, session 1, five-turn slice:

1. Extraction is a cache miss and writes both response cache and memory backends.
2. Replaying the same extraction payload is a cache hit with zero upstream requests.
3. Recall, Answer, and Judge traverse the correct Gateway and explicit stage.
4. Embeddings traverse the Embedding Gateway without response caching.
5. Existing scopes, indexes, collections, and cache files remain intact.
