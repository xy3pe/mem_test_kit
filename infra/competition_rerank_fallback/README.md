# Competition Rerank Fallback

This overlay changes only the competition API `PipelineRetriever` rerank stage.

- If `len(parsed.raw) > 8000`, rerank is skipped and retrieval continues with uncalibrated fused ordering.
- If the assembled reranker raises `BackendError`, rerank is recorded as degraded and retrieval continues with the same uncalibrated path.
- Other exceptions are not swallowed.
- Add/Search contracts, authentication, query rewrite, models, Gateways and storage are unchanged.

Open-source and commercial images are derived separately from their exact running base images.

## Build

Use a new immutable tag and never overwrite the running image tag.

```bash
cd infra/competition_rerank_fallback

docker build --pull=false -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261106-rerank-fallback-v1 .

docker build --pull=false -f Dockerfile.commercial \
  -t aml-commercial-v1-api:20261106-rerank-fallback-v1 .
```

## Verify

```bash
docker run --rm --network none \
  -v "$PWD:/workspace:ro" -w /workspace \
  -e PYTHONPATH=/workspace \
  aml-commercial-v1-api:20261106-rerank-fallback-v1 \
  python -m unittest tests.integration.competition_memory.test_rerank_fallback_overlay -v
```

`PYTHONPATH` must not include `/app/agent-memory`; that source tree shadows the production
`site-packages` overlay in the base image.

Check that only the target retriever changed. Compare the same four files against the selected base image:

```bash
docker run --rm --entrypoint sh \
  aml-commercial-v1-api:20261106-rerank-fallback-v1 -c \
  'sha256sum /usr/local/lib/python3.11/site-packages/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py \
             /usr/local/lib/python3.11/site-packages/jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py \
             /app/adapter/aml_adapter/service.py \
             /app/runtime/memory.yml'
```

## Release

Update only the selected service image, then recreate only its `api` container:

```bash
# Open source
cd /home/agent-memory/services/aml-open-source-v1
# AML_API_IMAGE=aml-open-source-v1-api:20261106-rerank-fallback-v1
docker compose --env-file server.env up -d --no-deps --force-recreate api

# Commercial
cd /home/agent-memory/services/aml-commercial-v1
# AML_API_IMAGE=aml-commercial-v1-api:20261106-rerank-fallback-v1
docker compose --env-file server.env up -d --no-deps --force-recreate api
```

Keep Redis, Elasticsearch, Milvus, MinIO, etcd and all Gateways running. State volumes and existing
memories must not change.

## Rollback

Restore the service-specific `AML_API_IMAGE` and recreate only that `api` container:

- Open source: `aml-open-source-v1-api:20261106-search-concurrency-v3`
- Commercial: `aml-commercial-v1-api:20261102-schema-cache-redis-v1`
