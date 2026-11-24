# Competition Query Chunk Fusion Overlay

This overlay adds bounded long-query chunking and cross-chunk fusion to both competition APIs.

## Runtime contract

- A query is split at paragraph, sentence, clause and Unicode hard boundaries.
- Each chunk is at most 4096 characters; the target size is 3072 characters.
- At most the first 32 chunks are processed. Chunks 33 and later are dropped without failing
  Search; trajectory metadata records `truncated=true` and `dropped_chunks`.
- Query rewrite runs at most once. Inputs over 12000 characters skip rewrite and go directly to
  chunking.
- Queries over the 4096-character hard limit write one structured event to
  `AML_DIAGNOSTIC_LOG` (`stage=query.parser`, `event=long_query_plan`) with a stable SHA-256,
  character counts and chunk statistics. The raw query content is never logged.

  ```text
  Competition long query plan: query_sha256=... query_chars=... normalized_chars=...
  chunks_original=... chunks_kept=... dropped_chunks=... chunk_chars_min=...
  chunk_chars_max=... chunk_chars_total=... embedding_batches=...
  rewrite_enabled=... rewrite_skipped=...
  ```

  Embedding failures write `stage=query.embedding`, `event=fallback` with `batch_start`,
  `batch_size`, `batch_chars`, `max_input_chars` and the same `query_sha256`, so a plan and its
  failed batch can be correlated without storing content.
- Embedding is called in batches of at most 8 chunks. A failed batch loses vector recall, while
  keyword and graph recall continue.
- Each retained chunk runs the existing recall path. Chunk-local fuser scores are accumulated by
  unit ID. Candidates are point-read once on `RECALL_GET_RANK`.
- Each retained chunk reranks the same candidate set. Multi-chunk scores are averaged. A backend
  error degrades the whole rerank stage to accumulated fusion order.
- API schema, authentication, Add behavior, storage layout, model configuration, keys, RPM, TPM,
  concurrency and fingerprints are unchanged.

## Build

Use the two images currently running in production as separate bases:

```bash
docker build --pull=false -f Dockerfile.open-source \
  --build-arg COMPETITION_BASE_IMAGE=aml-open-source-v1-api:20261106-chunk-fusion-v2 \
  -t aml-open-source-v1-api:20261109-long-query-diagnostics-v1 .

docker build --pull=false -f Dockerfile.commercial \
  --build-arg COMPETITION_BASE_IMAGE=aml-commercial-v1-api:20261106-chunk-fusion-v2 \
  -t aml-commercial-v1-api:20261109-long-query-diagnostics-v1 .
```

## Tests

```bash
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@e685df616bbe729335da3a357568c6347b036545" \
  python -m unittest \
    tests.unit.competition_memory.test_query_chunker \
    tests.unit.competition_memory.test_query_chunk_parser \
    tests.integration.competition_memory.test_query_chunk_retriever -v
```

Container-only verification:

```bash
docker run --rm --network none \
  -v "$PWD:/workspace:ro" -w /workspace -e PYTHONPATH=/workspace \
  aml-open-source-v1-api:20261106-chunk-fusion-v2 \
  python -m unittest \
    tests.unit.competition_memory.test_query_chunker \
    tests.unit.competition_memory.test_query_chunk_parser \
    tests.integration.competition_memory.test_query_chunk_retriever -v
```

Run the same command with the commercial image.

## Release boundary

Deploy only after explicit approval. Change only the target service `AML_API_IMAGE`, then recreate
only that service's `api` container. Do not recreate or clear Redis, Elasticsearch, Milvus, MinIO,
Gateway runtime state or persistent volumes.

Rollback tags:

- Open source: `aml-open-source-v1-api:20261106-rerank-fallback-v1`
- Commercial: `aml-commercial-v1-api:20261106-rerank-fallback-v1`
