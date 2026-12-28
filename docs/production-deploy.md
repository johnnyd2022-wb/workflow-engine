# Production deployment safeguards

Run `scripts/run_prod.sh` from current `origin/main` with clean tracked files. The
script fetches main itself and refuses staged or unstaged tracked changes, unavailable
origin, or a different commit. Detached HEAD at current main is allowed. Nothing is built here:
the app and MCP server run the images CI built from that commit and promoted once they had passed on
test (`docs/deploy-registry-cd.md`), so local files can't enter them. The script neither checks out,
resets, nor stashes the operator's work. It checks tracked files again after fetching the images,
before starting the database or taking a backup, and rejects a changed commit even if that commit is
now current main. Treat tracked files as read-only during a deployment; Git checking cannot prevent a
concurrent editor.

Before any of that it checks that main's pipeline for the commit has passed, full test suite included
(`scripts/check_main_tested.py`, `docs/main-fast-lane.md`). A merge that has only just reached the
test site is refused until then.

The deployment is still a **human action**. Nothing in this change deploys production.
For an isolated checkout, a human can use:

```bash
git fetch origin main
git worktree add --detach ../workflow-engine-prod-deploy origin/main
cd ../workflow-engine-prod-deploy
scripts/run_prod.sh
```

Use `PROD_HOST_PORT` to override the default loopback-only port, 8010. The tunnel
must point to that same port. Docker, Git, tar, Python 3, curl, and `flock` are required.
One lock under `$HOME/.cache/workflow-engine/` serializes deployments across worktrees
for the same operator. Use a single deployment account: this is not a cross-user or
cross-host deployment lock. Do not run other deployment tooling concurrently.

## Backup and migration

Secrets come from KeePassXC. A failed secret export, a missing image, database startup,
`pg_dump`, or archive listing aborts the deployment. A custom-format dump is taken
**every time**, including for a database without Alembic metadata. It is saved under
`~/db-backups/workflow-engine-prod/` (override with `PROD_DB_BACKUP_DIR`) with a unique
name and mode 0600. Failed dumps are removed. The deploy prints its path only after
`pg_restore -l` succeeds, then runs migrations using the new, uniquely tagged image.

Archive listing checks readability; it does **not** prove full restoration.
This deployment does not upload backups off-host or schedule retention. See
[database recovery](database-recovery.md) and `scripts/prod_backup.sh` for the separate
recovery and backup processes.

## Candidate and handover

The old app keeps serving through the image check, backup, migrations, and candidate check.
The candidate uses the same new image, configuration, network, and upload volumes as
the replacement, with no published host port and no restart policy. Its internal HTTPS
health endpoint checks application startup and database connectivity. Each probe has a
five-second timeout, with up to 60 attempts two seconds apart.

Once the candidate is healthy, it is removed, the existing app is renamed and stopped,
and the new app starts on the existing loopback port. This is a **brief interruption**,
not a zero-downtime switch. The second startup and the published endpoint must pass
health checks too. A health check is not a full functional smoke test.

A failed candidate leaves the old app untouched. A failure or INT/TERM signal during
handover removes the failed replacement, restores the old container's name, restarts
it, and checks its published health endpoint. The deploy still exits nonzero. Failed
recovery prints `CRITICAL` and requires manual intervention. A first deployment has no
old app to restore. SIGKILL, power loss, or Docker daemon failure can bypass cleanup.

**Migrations are not reversed.** The old app runs against the migrated schema during
candidate checks and after rollback. Releases therefore need backward-compatible
migrations. Destructive migrations require a separately planned maintenance/recovery
procedure. Database restoration must account for writes made after the backup.
Candidates also connect to the real database and share upload volumes: startup hooks
must be safe while two app containers coexist.

## Manual app recovery after a successful deploy

The successful deploy prints the stopped previous container name
`workflow-engine-prod-previous-<release>`. It retains the previous image, environment,
port bindings, restart policy, and mounts. After checking schema compatibility, a human
can restore it without rebuilding an old checkout:

```bash
# Replace PREVIOUS_CONTAINER with the exact name printed by the deploy.
docker stop workflow-engine-prod
docker rename workflow-engine-prod workflow-engine-prod-failed-UNIQUE
docker rename PREVIOUS_CONTAINER workflow-engine-prod
docker start workflow-engine-prod
curl --max-time 5 -kfs https://127.0.0.1:8010/healthcheck
```

Use the configured port if different. Keep the failed container for diagnosis and
check real login/application flows before declaring recovery complete. Checking out
an old tag and calling `run_prod.sh` is deliberately refused by the current-main guard.
Remove retained stopped containers and unused release images manually after acceptance;
the deploy does not prune recovery artifacts automatically. Host failure recovery and
a full real-world rollback rehearsal remain operational work.

## Automated evidence

`uv run pytest --noconftest tests/test_prod_deploy.py -q` runs the real deployment and
backup shell scripts in disposable Git repositories against a fake Docker command.
It exercises source guards, backup failures, migration/candidate failures, successful
first/replacement deploys, interrupted/failed handover, and restoration of the old
container. It uses no production secrets, Docker daemon, or database. This verifies
orchestration; it is not a live production deployment or a real container rehearsal.

## The admin site's database login

The staff admin site doesn't share the customer app's database login. It has two of its own,
`workflow_admin` and `workflow_admin_2`, which may use only the tables listed in
`app/admin_site/db_role.py`; Postgres refuses everything else. The site uses one at a time and they take
turns, so a deploy never changes the login of the site that is running. `scripts/run_admin.sh`:

1. reads the site's own password from KeePassXC (`ADMIN_DB_PASSWORD_TEST` or `ADMIN_DB_PASSWORD_PROD`),
   and stops if there is none. Create it once with `python3 scripts/test_secrets.py init` or
   `python3 scripts/prod_secrets.py init`;
2. as the database owner, sets up the login the running site is **not** using: password and exactly the
   permissions on the list (`workflow admin-db-role apply`);
3. signs in with the new image and checks every permission (`workflow admin-db-role check`), then starts the
   new site beside the old one to see that it answers;
4. swaps them. If the new site doesn't answer, or the script is stopped, it starts the old one again;
5. renames the old site to `-discarded`, switches its login off (no sign-in, no password, no permissions:
   `workflow admin-db-role retire`) and removes it. Only then does it report success.

The site checks its login again as it starts, and in test and production it won't serve pages on any
other. An app deploy doesn't change these logins, so when a migration recreates a table on the list, deploy
the admin site afterwards. Passwords go to the containers by name, and Postgres is sent only a hash.

To change the password, **rename** the KeePassXC entry (keep the old one), run `init` again and deploy the
admin site. The running site keeps its old password until it is replaced. Delete the old entry once the new
site is up.

### If a deploy of the admin site goes wrong

**Run `scripts/run_admin.sh` again.** That is the fix in every case below; it is safe to repeat.

- *It said the site was not replaced.* Staff still have the old site. Fix what the message names first.
- *It was killed outright, or the machine restarted.* Staff may have no site until you run it again. It starts
  by putting the old site back, or by finishing the swap if the new one works.
- *It said the old login could not be switched off.* The new site is up, but the old login may still have
  wider permissions than it should, so don't leave it.

If the script can't run at all and staff have no site, put the old one back by hand (production names; on
test they start `workflow-engine-admin-test`). It works only while `workflow-engine-admin-previous` exists. Never
start a `-discarded` one: its login is off, so staff couldn't use it.

```bash
docker ps -a --filter name=workflow-engine-admin      # is there a -previous container?
docker rm -f workflow-engine-admin                    # the new one that doesn't work, if there is one
docker rename workflow-engine-admin-previous workflow-engine-admin
docker start workflow-engine-admin
```

## Shared rate-limit store (Valkey)

Every rate limit (sign-in, the contract portal, telemetry, the MCP bearer path, client
registration) is counted in a shared Valkey, because the app runs two gunicorn workers and
counts kept in memory would be per worker: every limit twice as loose (design review S4).

| | Test | Production |
|---|---|---|
| Container | `valkey-test` | `valkey-prod` |
| Network | `workflow-observability` (the test app's) | `workflow-engine-prod` (the app's) |
| Volume | `valkey-test-data` | `valkey-prod-data` |
| App config | `[ratelimit] host = valkey-test` in `test.ini` | `[ratelimit] host = valkey-prod` in `prod.ini` |
| Password | `VALKEY_PASSWORD_TEST` (CI/CD variable) or KeePassXC `workflow-engine/VALKEY_PASSWORD_TEST` | KeePassXC `workflow-engine/VALKEY_PASSWORD_PROD` (`scripts/prod_secrets.py`) |

`scripts/run_valkey.sh [test|prod]` starts it from the pinned official image
(`valkey/valkey:9.1.3`) with `--restart unless-stopped`, the named volume, a health check, and
**no published port**: only containers on the app's network reach it. The password goes to the
container by name in its environment (`REDISCLI_AUTH`, which `valkey-cli` reads, so the health
check never names it); from there it is written into the server's config on stdin (`requirepass`, the
setting the founder decision names). It runs as the `valkey` user. The password is never on a command
line, in a committed file, or in a log; the app builds `redis://:<password>@valkey-<env>:6379/0`
in memory and its log scrubber removes credentials from any URL. The script is idempotent: a
running instance that answers with this password is left alone, a stopped one is started, a
missing one is created. It never removes a container or a volume.

`scripts/run_prod.sh` requires `VALKEY_PASSWORD` and runs `run_valkey.sh prod` after the database
is up, before migrations and the app. `deploy_test_simple.sh` and `run_test.sh` do the same for
test when they can find the password; without it they warn and carry on. The public MCP server
gets `BIZE_RATELIMIT_URI=redis://valkey-<env>:6379/0` and `VALKEY_PASSWORD`, so its own per-caller
windows are shared too.

What happens without it, or when it fails:

- More than one worker and no store: the app logs `ratelimit.no_shared_store` at start, and MCP
  cannot be switched on (`workflow mcp enable` fails; the settings page gets a 409 saying why).
  Single-process local dev keeps in-memory counts.
- The store is unreachable at runtime: limited routes fail closed with **503** and `Retry-After`
  (no in-memory fallback, no swallowed errors). Sign-in and the MCP bearer path stop until Valkey
  answers again; everything else is unaffected. `python3 scripts/preflight.py` reports its health.

**First run on production (founder):** `python3 scripts/prod_secrets.py init` (creates
`VALKEY_PASSWORD_PROD`, never overwrites), then `scripts/run_prod.sh` as usual. For test, add
`workflow-engine/VALKEY_PASSWORD_TEST` to KeePassXC and the same value as the protected, masked
CI/CD variable `VALKEY_PASSWORD_TEST`. Tracked on the board: `wb doc GL-002 steps`.

**Rotating the Valkey password.** The running container keeps the password it was created with, and
`run_valkey.sh` refuses (exit 1, nothing touched) when the new one does not match. Rate-limit counts
are disposable, so rotation is: change the KeePassXC entry (and the CI/CD variable for test),
`docker rm -f valkey-<env>` (the volume stays), then deploy. Expect sign-in to answer 503 for the
seconds between the removal and the new app container.

## Manual staging deployment

`scripts/run_test.sh` now uses the same shared checkout, backup, candidate, and app
rollback helpers (`scripts/deploy_common.sh`). It requires clean tracked files at current main, checks
again after building, and holds a separate `test-deploy.lock` for the same operator.
Staging and production have separate container names, images, backup directories,
ports, credentials, and locks; neither can replace the other's app.

The manual staging path:

1. Resolves the test session/Google/database credentials before changing Docker.
   `POSTGRES_PASSWORD_TEST` takes priority over `POSTGRES_PASSWORD`; absent both,
   the test config loader resolves the password as before. Optional Xero credentials
   default to empty and telemetry lookup is best-effort.
2. Builds `workflow-engine:test-<release>` while the old app remains running.
3. Requires the existing `workflow-engine-test-db` container to be running and creates
   a private, validated dump under `~/db-backups/workflow-engine-test/` (override with
   `TEST_DB_BACKUP_DIR`). It never recreates or restores the shared development/test DB.
4. Ensures the `workflow-observability` network exists and runs migrations with the new
   image. An unknown branch-only migration aborts; the deploy never automatically
   downgrades the shared database. The host-gateway alias lets the image reach the
   configured test database port 8401 on Linux Docker.
5. Checks an internal candidate on 8001, then hands over `127.0.0.1:8001` (override the
   host port with `TEST_HOST_PORT`) with the same app rollback and retention behavior
   described above. Point the staging tunnel at this loopback endpoint.

Run from a current-main checkout with clean tracked files; untracked reports can stay:

```bash
scripts/run_test.sh
# Optional: TEST_HOST_PORT=8011 scripts/run_test.sh
```

For manual recovery, use the previous staging container name printed by this script,
replace `workflow-engine-prod` with `workflow-engine-test` in the recovery commands
above, and check the configured staging port. The same migration/host-failure caveats
apply. Staging's existing container-local upload storage remains unchanged; the backup
here is PostgreSQL only, not uploaded files.

This change covers **human-triggered `run_test.sh`**. Registry-based CI still calls
`scripts/deploy_test_simple.sh` with a tested image ref and has its own `:test-stable`
rollback pipeline. That path does not use these new helpers or this lock. Do not run a
manual staging deployment concurrently with CI deployment. This change does not deploy
staging or migrate the shared database during development/testing of the scripts.
