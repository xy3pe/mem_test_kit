# Competition Query Chunk Fusion Overlay

- This directory overlays only the competition API query parser, query chunker and
  `PipelineRetriever`.
- Build open-source and commercial images separately from their exact deployed base images.
- Process at most the first 32 chunks. Chunks 33 and later are dropped; never fail Search or return
  `query_too_large` because of chunk count.
- Keep the 4096-character per-chunk hard limit and embedding batches of at most 8 chunks.
- Query rewrite runs once at most and is skipped above 12000 input characters. The 4-second SDK
  timeout and `X-Mem2-Request-Timeout-Ms: 4000` header must stay aligned.
- Embedding or rerank upstream failure must degrade to the remaining recall path and still return
  a Search result. Do not add API retries.
- Do not modify Add extraction, API schema, authentication, model or key configuration, storage,
  Gateway behavior, fingerprints or persistent volumes.
- Tests use fake providers, fake storage and in-process modules; never access production data.
- Deployment replaces only the selected service `AML_API_IMAGE` and recreates only its `api`
  container, after explicit approval.
