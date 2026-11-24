# Competition Rerank Fallback Overlay

- This directory overlays only the competition API `PipelineRetriever` rerank stage.
- Build open-source and commercial images separately from their exact currently deployed base images.
- Do not modify API schemas, authentication, Add extraction, query rewrite, model settings, Gateways, storage or runtime volumes.
- The 8,000-character limit applies to `parsed.raw`; exactly 8,000 characters still enters rerank.
- Catch only reranker `BackendError` and continue with uncalibrated fused ordering. Do not add retries or catch arbitrary programming errors.
- Tests use in-memory fake domain, parser and reranker objects; never access production providers or stores.
- Deployment replaces only the selected service `AML_API_IMAGE` and recreates only that service's `api` container.
