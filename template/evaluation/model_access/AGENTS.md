# Business Model Access

This package owns payload construction, logical attempts, deadlines, retries, protocol checks, and
business-side model-call auditing.

- One business attempt sends one request to the local Gateway.
- The Gateway owns key selection, admission, cache lookup, and a single upstream forward.
- Stage is supplied by explicit business wiring, never inferred from prompt text.
- Extract requests may replace `[ID: <uuid>]` markers with request-local ordinal placeholders before
  the Gateway call and must restore the current request UUIDs before returning to the SUT. When this
  normalization is enabled, extraction uses `exact-chat-v1`; the Gateway remains payload-transparent.
- `EmbeddingAdapter` must inherit the fixed SUT `Embedder` contract; query retrieval uses the official
  inherited `embed_query()` path and must not rely on duck typing or local fallbacks.
- SDK retry and operator-internal retry stay disabled; retry decisions happen here.
- Audit rows contain hashes, lengths, status, usage, and correlation fields, never API keys or full
  prompts/responses.
- `model_io_capture.py` is the only full request/response diagnostic path. It is business-side,
  stage-filtered, bounded, append-only, and must never alter model output or retries.
- `contracts/` remains the canonical source for identity and event schemas.
- `sut_embedding.py` injects the existing EmbeddingCall into native provider seams and records each actual attempt, usage, cache origin and elapsed time; it never changes retrieval candidates or rankings.
- Do not put scheduler, key-pool, RunStore, or artifact lifecycle logic in this package.
- `task_protocols.py` owns protocol registration, answer/judge input assembly and deterministic
  resolution. It does not perform upstream calls or infer a stage from prompt text.
- Answer protocol input must not expose gold answers; gold is only available when building judge input.

Tests live under `tests/unit/evaluation/model_access/` and
`tests/integration/evaluation/model_access/`.
