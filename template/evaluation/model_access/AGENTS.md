# Business Model Access

This package owns payload construction, logical attempts, deadlines, retries, protocol checks, and
business-side model-call auditing.

- One business attempt sends one request to the local Gateway.
- The Gateway owns key selection, admission, cache lookup, and a single upstream forward.
- Stage is supplied by explicit business wiring, never inferred from prompt text.
- `EmbeddingAdapter` must inherit the fixed SUT `Embedder` contract; query retrieval uses the official
  inherited `embed_query()` path and must not rely on duck typing or local fallbacks.
- SDK retry and operator-internal retry stay disabled; retry decisions happen here.
- Audit rows contain hashes, lengths, status, usage, and correlation fields, never API keys or full
  prompts/responses.
- `model_io_capture.py` is the only full request/response diagnostic path. It is business-side,
  stage-filtered, bounded, append-only, and must never alter model output or retries.
- `contracts/` remains the canonical source for identity and event schemas.
- Do not put scheduler, key-pool, RunStore, or artifact lifecycle logic in this package.

Tests live under `tests/unit/evaluation/model_access/` and
`tests/integration/evaluation/model_access/`.
