# Competition Gateway Router

The router is an internal Nginx instance on port `18000`. It is the only LLM target the competition
API should use:

```text
API -> http://gateway-router:18000/v1 -> active legacy/next LLM Gateway
```

The router must not be published on the host or the public Nginx server. It forwards the request body
and all Gateway headers unchanged, uses a 905 second upstream timeout, and never retries another
Gateway.

`llm-proxy` and `llm-proxy-green` are retained only under the `legacy` Compose profile. The current
production slot is `llm-proxy-next`, using `gateway-v3` and `gateway-runtime-next`.

## Files

- `nginx.conf.template`: Nginx configuration with `__ACTIVE_GATEWAY__`.
- `nginx.main.conf`: fixed main configuration, includes `/etc/nginx/router.d/*.conf`.
- `switch_backend.py`: checks `/health`, renders the active backend, runs `nginx -t`, then reloads.
- `compose.overlay.yml`: internal router service and API base URL override.
- `host-nginx-aml-memory-https.conf`: host HTTPS API entrypoint. It routes `/add`, `/search`, and
  `/commercial/*` to the commercial API, disables proxy buffering, and leaves `/open-source/*` on
  the open-source API.

## Switch

```bash
python infra/competition_gateway_router/switch_backend.py \
  --backend llm-proxy-next:8000 \
  --template infra/competition_gateway_router/nginx.conf.template \
  --output /path/to/router/default.conf \
  --env-file /path/to/server.env \
  --compose-file /path/to/compose.yml \
  --compose-file /path/to/compose.router-override.yml
```

The host directory containing `default.conf` must be mounted as
`/etc/nginx/router.d` so an atomic file replacement is visible to the container. Do not bind mount only
the individual config file. `nginx.main.conf` is mounted separately at `/etc/nginx/nginx.conf`.
Keep `nginx.main.conf` outside the mounted fragment directory so the wildcard include cannot load main
directives a second time.

The script sends the health preflight through the router container:

```text
docker compose exec -T gateway-router wget -qO- http://BACKEND/health
```

After a successful reload:

1. New requests go to the selected backend.
2. Existing requests continue on the old Nginx worker until they complete.
3. Wait for the old Gateway `/metrics` to report `active=0` and `queued=0`.
4. Stop the old Gateway only after its request count has remained stable for at least 60 seconds.

The API's `AML_LLM_BASE_URL` must be `http://gateway-router:18000/v1`. Its Gateway local token remains
unchanged.

The router must not be published through the host Nginx. The public API entrypoint is the separate
`host-nginx-aml-memory-https.conf` server configuration.
