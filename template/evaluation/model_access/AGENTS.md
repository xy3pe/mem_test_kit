# Business Model Access

This package owns payload construction, logical attempts, deadlines, retries, protocol checks, and
business-side model-call auditing.

- One business attempt sends one request to the local Gateway.
- The Gateway owns key selection, admission, cache lookup, and a single upstream forward.
- Stage is supplied by explicit business wiring, never inferred from prompt text.
- SDK retry and operator-internal retry stay disabled; retry decisions happen here.
- Audit rows contain hashes, lengths, status, usage, and correlation fields, never API keys or full
  prompts/responses.
- `contracts/` remains the canonical source for identity and event schemas.
- Do not put scheduler, key-pool, RunStore, or artifact lifecycle logic in this package.

Tests live under `tests/unit/evaluation/model_access/` and
`tests/integration/evaluation/model_access/`.
