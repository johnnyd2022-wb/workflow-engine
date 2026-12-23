# Production config: what must stay in step

From the production review of 5 October 2026. The whole review is on the WB board:
`wb doc PROD-PLAN bringup`. Section 3 stays here, with its number, because tests cite it. How
production is set up is in [production-and-admin-plan.md](production-and-admin-plan.md).

## 3. `app/config/prod.ini` gaps

All closed. Each one is a value that another file has to agree with.

- `[xero] redirect_uri` is `https://biz-e.app/crm/xero/callback`, the route in
  `app/features/crm/routes/oauth_routes.py`. Pinned by `tests/test_prod_config_bringup.py`.
- `[evidence]` and `[process_docs]` have `storage_root` set to the two volumes
  `scripts/run_prod.sh` mounts (`/data/evidence`, `/data/process_docs`). Pinned by
  `tests/test_prod_config_bringup.py`.
- `[app]` has no `secret_key`, on purpose. Production takes the Xero token key from
  `XERO_TOKEN_ENCRYPTION_KEY` in the environment and refuses to start without it. Pinned by
  `tests/test_config_xero_token_secret.py`.
- `[google_sign_in] enabled` may only be on while `scripts/run_prod.sh` passes the Google client.
  Without `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in the environment the app refuses to
  start. Pinned by `tests/test_prod_config_bringup.py`.
- `[observability]`: `otel_enabled` and `rum_enabled` are `false`. They once pointed at
  `localhost`, which inside the container is the container itself, so nothing could be collected.
  To turn a pipeline on, point it at a real collector first, then set the switch and the consent
  flag. `tests/test_prod_config_observability.py` fails if a switch is on with a loopback address.
- `[docker]` and `[database]` agree with `scripts/prod_db.sh`: the app reaches
  `workflow-engine-prod-db` by name on port 5432, and 8432 is that container's published port on
  this machine only. Pinned by `tests/test_prod_config_bringup.py`.
