# Competition Search Concurrency

This overlay replaces the same-user exclusive gate used by Add and Search with a fair per-user
reader/writer gate. Multiple Search requests for one user can run concurrently. Add remains exclusive,
and a queued Add blocks later Search requests until it finishes.

Property extraction and query rewrite remain in their existing API base images. Do not build from an
upstream generic tag: derive each candidate from the exact API image currently used by that leaderboard.

The final candidate tags are commercial `20261106-search-concurrency-v2` and open-source
`20261106-search-concurrency-v3` (v2 plus the 4-second query-rewrite timeout). Production has not been switched;
keep both currently running API containers on their existing immutable tags until a separate release
window is authorized.

## Build

```bash
docker build --pull=false \
  --build-arg COMPETITION_BASE_IMAGE=aml-commercial-v1-api:20261102-schema-cache-redis-v1 \
  -f Dockerfile.commercial \
  -t aml-commercial-v1-api:20261106-search-concurrency-v2 .

docker build --pull=false \
  --build-arg COMPETITION_BASE_IMAGE=aml-open-source-v1-api:20261104-query-rewrite-prompt-v1 \
  -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261106-search-concurrency-v2 .

cd ../competition_query_rewrite
docker build --pull=false -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261106-search-concurrency-v3 .
```

The Dockerfiles default to those exact base images. Use a new immutable tag; never overwrite the
running image tag.

## Verify

Run the unit and integration tests inside each candidate image:

```bash
docker run --rm --network none -v "$PWD:/workspace:ro" -w /workspace \
  -e PYTHONPATH=/app/adapter:/workspace \
  aml-commercial-v1-api:20261106-search-concurrency-v2 \
  python -m unittest \
    tests.unit.competition_memory.test_search_concurrency \
    tests.integration.competition_memory.test_search_concurrency -v
```

Repeat with `aml-open-source-v1-api:20261106-search-concurrency-v3`.

Check that only the intended files changed:

```bash
docker run --rm --entrypoint sh \
  aml-commercial-v1-api:20261106-search-concurrency-v2 -c \
  'sha256sum /app/adapter/aml_adapter/admission.py \
             /app/adapter/aml_adapter/service.py \
             /app/adapter/aml_adapter/app.py \
             /app/adapter/aml_adapter/state.py \
             /app/runtime/memory.yml'
```

## Full-chain Simulation

The `simulation/` directory defines isolated Redis, Elasticsearch, Milvus, Gateways and a mock model
upstream. It does not publish storage ports and must not share production volumes or keys.

The API resolves `gateway-router:18000/v1`. The router selects `llm-proxy` (blue) or
`llm-proxy-green`; both use the same versioned cache, while state and audit files are separate.

```bash
docker compose \
  --project-name search-concurrency-e2e-commercial \
  -f simulation/compose.yml \
  --env-file simulation/commercial.env \
  up -d --wait

docker run --rm --network search-concurrency-e2e-commercial_default \
  -v "$PWD:/workspace:ro" -w /workspace -e PYTHONPATH=/workspace \
  -e COMPETITION_E2E_API_KEY=e2e-commercial-memory-key \
  -e COMPETITION_E2E_KIND=commercial \
  -e COMPETITION_E2E_EXPECTED_LLM_MODEL=qwen3.8-max-0902 \
  --entrypoint python aml-commercial-v1-api:20261106-search-concurrency-v2 \
  -m unittest tests.e2e.competition_memory.test_search_concurrency_e2e -v

docker compose \
  --project-name search-concurrency-e2e-commercial \
  -f simulation/compose.yml \
  --env-file simulation/commercial.env \
  down -v
```

Run the equivalent commands with `open-source.env`, project
`search-concurrency-e2e-open-source`, the `v3` open-source image, and port `18112`.

Switch the isolated router after both Gateway health checks pass:

```bash
python infra/competition_gateway_router/switch_backend.py \
  --backend llm-proxy-green:8000 \
  --template infra/competition_gateway_router/nginx.conf.template \
  --output simulation/runtime/gateway/commercial/router/default.conf \
  --compose-file simulation/compose.yml
```

Do not stop a Gateway until its `/metrics` reports `active=0`, `queued=0`, and the request count has
remained stable for at least 60 seconds.

## Release Boundary

After the phase gates pass, replace only the target service's `AML_API_IMAGE` and recreate only `api`:

```bash
docker compose --env-file server.env up -d --no-deps --force-recreate api
```

Keep Redis, Elasticsearch, Milvus, MinIO and Gateways running. Do not change the state slug or
`memory.yml`. Roll back by restoring the previous image tag and recreating only `api`; keep the existing
state volume.
