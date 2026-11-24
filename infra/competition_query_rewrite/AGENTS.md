# Competition Query Rewrite Overlay

- This directory only overlays the open-source competition API Query Parser.
- The prompt is immutable in the image; changing it requires a new image tag and a fresh method hash.
- The rewrite LLM call has a fixed 4-second request timeout. Timeout and all other LLM failures must
  return the sanitized raw query; do not add retries or a global LLM timeout change in this overlay.
- The parser accepts only strict JSON with one non-empty string `rewritten` value. `null`, empty output,
  invalid JSON and LLM failures fall back to the sanitized raw query.
- Do not add recent context, retriever status fields or compatibility shims that the current
  `98ac517` runtime does not define.
- Do not modify Add extraction, Schema Temporal, Redis indexes, Elasticsearch, Milvus, Gateways or the
  commercial API from this overlay.
- Tests use fake LLM/tokenizer/embedder objects and never access production providers or stores.
- Deployment must derive from the current open-source API image and replace only `api`.
