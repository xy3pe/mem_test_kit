# Competition Open-Source Query Rewrite Overlay

This overlay adds an explicit rewrite prompt and strict JSON output contract to the open-source
competition API. The final candidate derives from the verified Search concurrency image so the
Redis prefix index, Schema extraction cache and per-user Search concurrency remain present.

The prompt was introduced by `openJiuwen/agent-memory` `mem2.0` commit `63f11a57` and is unchanged
at `origin/mem2.0` commit `b458eca`. The competition
variant has no recent-context input and never permits `null`; every valid rewrite is one non-empty
search phrase. The rewrite LLM call uses a 4-second request timeout. A timeout, invalid output
or any other LLM failure falls back to the sanitized raw query.

## Files

| File | Purpose |
| --- | --- |
| `simple_query_parser.py` | Query rewrite prompt, 4-second LLM timeout, strict JSON parser and raw-query fallback |
| `Dockerfile.open-source` | Derives from `aml-open-source-v1-api:20261106-search-concurrency-v2` |

## Build

Use a new immutable tag. Do not overwrite the running image tag.

```bash
cd infra/competition_query_rewrite

docker build --pull=false -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261106-search-concurrency-v3 .
```

Verify the parser and inherited Redis index files inside the derived image before release:

```bash
docker run --rm --entrypoint python \
  aml-open-source-v1-api:20261106-search-concurrency-v3 -c \
  'import hashlib,inspect; from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import SimpleQueryParser; from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore; paths=[inspect.getfile(SimpleQueryParser),inspect.getfile(RedisKVStore)]; print("\n".join(f"{p} {hashlib.sha256(open(p,\"rb\").read()).hexdigest()}" for p in paths))'
```

## Release Boundary

The candidate image is `aml-open-source-v1-api:20261106-search-concurrency-v3`. It is not yet
released to production. After explicit release authorization, update only the open-source
service's `AML_API_IMAGE` and recreate only `api`. Keep Redis, Elasticsearch, Milvus, LLM
Gateway, Embedding Gateway and Rerank Gateway running. The commercial service is out of scope.

The image change affects subsequent Search query understanding only. It does not migrate or alter
stored memories, Redis prefix indexes, Elasticsearch indexes or Milvus collections.

## Rollback

Restore the previous `AML_API_IMAGE` (`aml-open-source-v1-api:20261104-query-rewrite-prompt-v1`)
and recreate only
the open-source `api` container.
