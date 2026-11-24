# Competition Search Concurrency Overlay

This directory only changes competition API admission so Search readers can overlap while Add remains an
exclusive writer.

## Boundaries

- Derive commercial and open-source images separately from their currently deployed API images.
- Copy only `admission.py` and `service.py` into `/app/adapter/aml_adapter/`.
- Do not change API routes, authentication, ledger schema, `memory.yml`, model settings, Gateway code,
  storage implementations or runtime volumes.
- Keep `workers=1` and the per-state `ProcessLock`; the gate is process-local.
- Preserve Add flight coalescing, payload conflict handling, queue limits and retry headers.
- Tests must use fake backends and temporary SQLite paths. Full-chain simulation must use isolated
  containers, storage and mock upstreams; never mount production state or keys.
- Do not deploy or recreate a production API without an explicit release request.
