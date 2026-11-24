# Competition Schema Extraction Cache

This overlay lets the competition API reuse the Gateway UUID response cache for Schema property extraction.
The cached response is keyed after normalizing `[unit_id=<uuid>]` markers, and the Gateway restores the
current request UUIDs before the API parses the response. Schema selection and every other LLM stage stay on
cache bypass.

## Files

| File | Purpose |
| --- | --- |
| `llm_extractor.py` | Forwards explicit request options from `call_llm_with_retry` to `LLM.chat` |
| `entity_schema_extractor.py` | Adds the cache profile only to property extraction |
| `Dockerfile.commercial` | Derives from the current commercial API image |
| `Dockerfile.open-source` | Derives from the current open-source API image |

The Dockerfiles intentionally layer this overlay on the two Phase 17 Redis-index images. Building from the older
commercial r4 or open-source r5 bases would silently remove the Redis prefix index from the released API.

## Build

Use a new immutable tag for each service. Do not overwrite the running image tag.

```bash
cd infra/competition_schema_cache

docker build --pull=false -f Dockerfile.commercial \
  -t aml-commercial-v1-api:20261102-schema-cache-redis-v1 .

docker build --pull=false -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261102-schema-cache-redis-v1 .
```

Verify the effective files inside each derived image before release:

```bash
docker run --rm --entrypoint python <derived-image> -c \
  'import hashlib,inspect; from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore; from jiuwen_memory.construction.extractor_impl.llm_extractor import ExtractorImpl; from jiuwen_memory.construction.extractor_impl.entity_schema_extractor import EntitySchemaExtractor; paths=[inspect.getfile(RedisKVStore),inspect.getfile(ExtractorImpl),inspect.getfile(EntitySchemaExtractor)]; print("\n".join(f"{p} {hashlib.sha256(open(p,\"rb\").read()).hexdigest()}" for p in paths))'
```

## Release Ordering

Deploy the LLM Gateway before the API so the old API continues to send unprofiled requests during the
Gateway restart. Unprofiled requests remain bypass and do not write cache rows.

1. Pause inbound requests to the target service and wait for in-flight Add requests to finish.
2. Copy the reviewed `gateway/cache_profiles.py` into the service's bind-mounted `gateway/` directory.
3. In the service's own `gateway-runtime/llm-gateway.json`, increment the revision, set
   `cache_mode=read-write`, and use a service-local path such as
   `/app/gateway-runtime/cache/schema-extract-v1/cache.sqlite3`.
4. Recreate only `llm-proxy` and require `/health` to report the new revision.
5. Stop only `api`; keep Redis, Elasticsearch, Milvus and the three Gateways running.
6. BGSAVE Redis, then run the Phase 17 `backfill`, `verify`, payload and fingerprint audits using the combined
   image. Do not start the new API until verify reports zero missing/extra members and scopes.
7. Update only that service's `AML_API_IMAGE`, then recreate only `api`.
8. Require `/health`, a stable-request Add/Search smoke, and Schema cache miss-then-hit evidence before
   moving to the other service.

Commercial and open-source use different API bases, state directories, Gateway configurations and cache SQLite
files. Never copy one service's cache database or use one combined API image for both.

## Release Boundary

Changing `AML_API_IMAGE` and recreating `api` does not enable caching by itself. The matching service's
`gateway-runtime/llm-gateway.json` must use a cache mode other than `bypass` and the `llm-proxy` container
must be restarted because cache mode is immutable per Gateway process. Only cache requests explicitly marked
`schema-extract-v1`; other competition LLM traffic remains bypass.

Validate in isolation with temporary Redis/ES/Milvus resources and a mock model upstream. Never share the
production Gateway cache, API state volume or memory backend with the simulation.

## Rollback

Restore the previous `AML_API_IMAGE`, recreate only `api`, and return the target Gateway to its previous
cache configuration. The cache contains only derived request/response data and is not a memory source of
truth.
