# Competition Schema Extraction Cache Overlay

This directory contains only the competition API source files needed to opt Schema property extraction into
`X-Mem2-Cache-Profile: schema-extract-v1`.

## Boundaries

- Keep Schema selection, ordinary extraction, dedup, merge, prompts, model parameters, storage and API
  contracts unchanged.
- Only property extraction may send `schema-extract-v1`; every other LLM call must remain bypass.
- Build separate commercial and open-source images from their current API bases. Never use one image for
  both services.
- Keep Gateway cache configuration and deployment state outside the API image.
- Tests must use fake providers and temporary SQLite paths. They must not contact production Gateways,
  model providers, Redis, Elasticsearch or Milvus.
- Do not deploy or recreate a production API from this directory without an explicit release request.
