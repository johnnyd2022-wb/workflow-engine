# How production and the staff admin site are set up

The October 2026 plan that built this, with every step and its status, is on the WB board:
`wb doc PROD-PLAN` and assessment `PROD-2026-10-07`. What only Johnny can do is in
`wb doc PROD-WHISTLEBIRD-STEPS steps`.

Deploying is covered in [deployment safeguards](production-deploy.md) and restoring in
[database recovery](database-recovery.md).

## Production

- **Addresses.** The app is `https://biz-e.app` (`app/config/prod.ini`), reached through the
  Cloudflare tunnel and behind Cloudflare Access for the founders group. Access must be widened
  before customers can use it. The route is managed in `terraform/cloudflare`.
- **Containers.** `workflow-engine-prod` (app, `127.0.0.1:8010`) and `workflow-engine-prod-db`
  (PostgreSQL 16, `127.0.0.1:8432`), on the Docker network `workflow-engine-prod`.
- **Volumes.** `workflow-engine-prod-db`, `workflow-engine-prod-evidence` and
  `workflow-engine-prod-process-docs`. Uploaded files are on the last two, not in the database.
- **Secrets** come from KeePassXC through `scripts/prod_secrets.py`, never from a file.
  `python3 scripts/prod_secrets.py check` lists which exist without printing a value. They move to
  AWS at go-live.
- **Environment name.** `prod` everywhere; `is_production` also accepts `production`.
- **Backups.** `scripts/prod_backup.sh` runs daily from cron: a full database dump, restored beside
  production as a check, then uploaded to Google Drive. It does not copy uploaded files.
- **Whistlebird's data** was copied from test with `scripts/tenant_copy.py`, which copies one
  organisation and nothing else. Never restore a dump of the test database into production: it
  holds thousands of test accounts with known passwords, and a Xero token that belongs to the test
  app.

## Staff admin site

A separate container from the same code (`app/admin_site/`), for biz-e staff only. It manages
organisations and customer support. Backups, deploys and data copies are not part of it.

- **Addresses.** Test is `https://admin-test.biz-e.app`, production `https://admin.biz-e.app`.
  `scripts/run_admin.sh` starts either one, and its header lists the ports, databases and volumes.
- **Sign-in** is Google or an enrolled passkey, for an allow-list. The Google address must be one
  Google is the authority for (a Workspace domain or gmail.com), so a personal Google account
  registered against a listed address is refused. One check guards every route not named public.
  Sessions end after 30 minutes idle or 12 hours.
- **One implementation** for the site and the command line, `app/admin_site/operations.py`. Every
  change is written to the organisation's audit log with the admin's email, or `cli`.
- **Its keys are its own.** It gets the database password, its session key, its Google client and
  the 2FA backup-code key, so staff can read a locked-out person their backup codes. It isn't given
  the Xero token key, so disconnecting Xero there doesn't revoke the token at Xero.
- **Signing in as a customer** was decided against on 2026-10-08.
- **Documents** kept for an organisation, such as signed contracts, are on the site's own volume.
