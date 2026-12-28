# Database backup and isolated restore rehearsal

Real tenants belong in the production database. Automated tests and demos belong in
separate databases containing synthetic data. Never restore real tenants into the
ordinary test database. The old `restore-db` shortcut now directs operators here.

## Backup

Run on the Docker host that holds the production database, using its actual container,
database and role names:

```bash
install -d -m 700 /var/backups/workflow-engine
python3 scripts/database_recovery.py backup \
  --container workflow-engine-prod-db --database workflow-engine \
  --user workflow_rw --directory /var/backups/workflow-engine
```

`pg_dump` creates a consistent custom-format archive. Files are private (0600), with an
atomic archive publish and a JSON SHA256 manifest. Failed dumps leave no partial file.
The immutable local source-image ID is saved for rehearsal compatibility. Preserve that
image on the recovery host; archives and manifests alone do not retain the Docker image.
Local backups are not off-host protection: copy both files to encrypted storage with
restricted access and a documented retention policy. This tool does not delete backups.
Monitor disk capacity and age of the newest successful manifest.

## Nightly scheduling

Install the service and timer from `deploy/systemd/workflow-database-backup.*` into
`/etc/systemd/system/`. Create `/etc/workflow-engine/database-backup.env` (0600):

```ini
WORKFLOW_CHECKOUT=/opt/workflow-engine
WORKFLOW_DB_CONTAINER=workflow-engine-prod-db
WORKFLOW_DB_NAME=workflow-engine
WORKFLOW_DB_USER=workflow_rw
WORKFLOW_BACKUP_DIRECTORY=/var/backups/workflow-engine
```

Use the real deployment paths; the defaults above are examples. The service runs as
root to access Docker and private backups. Run it manually and inspect its result before
enabling the timer:

```bash
sudo systemctl daemon-reload
sudo systemctl start workflow-database-backup.service
sudo journalctl -u workflow-database-backup.service --no-pager
sudo systemctl enable --now workflow-database-backup.timer
sudo systemctl list-timers workflow-database-backup.timer
```

It runs at 00:30 Pacific/Auckland with up to five minutes of jitter and catches missed
runs. A failed service needs an operator alert; installing this timer alone does not
provide alerting or remote copies.

## Rehearse

Use the archive and its adjacent JSON manifest:

```bash
scripts/db_restore.sh /var/backups/workflow-engine/ARCHIVE.dump /var/backups/workflow-engine/rehearsal-UNIQUE.json
```

The command verifies SHA256, creates a randomly named container using the saved image,
restores via a Unix socket, records structural counts, and removes its container and
volumes. No network, published ports or host mounts are attached. Data directories use
tmpfs; allow enough RAM for the restored database. It never stops or modifies the
source database or the shared test container. Do not use untrusted archives/manifests:
restoring a PostgreSQL archive executes database commands.

Successful evidence is only written after both restore and container cleanup succeed;
it contains no customer rows. The evidence file must be new. Retain it with the backup
and record the operator/date. This proves archive restoration, not full application
recovery or external integrations. Before go-live, rehearse the actual production
backup and record the application recovery procedure and time budget too.

## Uploaded files

Files people upload are not in the database. They are on three Docker volumes, and
`scripts/prod_backup.sh` archives all three after each dump. The two files are a pair and share a
name: `workflow-engine-prod-<time>.dump` and `workflow-engine-prod-<time>.files.tar.gz`.

Each run unpacks the archive and looks in it for every file the restored copy of the database
lists, by path, size and checksum. The log says `Pair verified` when all are there. If not, it says
`PROBLEM`, names each file and the run fails, with that day's pair saved and the older ones kept.
Process documents have no checksum on record, so only their path and size are checked.

| Folder in the archive | Volume | Holds |
|---|---|---|
| `evidence` | `workflow-engine-prod-evidence` | NP3 evidence |
| `process_docs` | `workflow-engine-prod-process-docs` | process documents |
| `admin_documents` | `workflow-engine-admin-documents` | the staff admin site's documents |

To bring one back, restore it into a new, empty volume and look at it before using it:

```bash
docker volume create restored-evidence
docker run --rm -i --network none -v restored-evidence:/restore --entrypoint tar postgres:16 \
  -C /restore --numeric-owner --strip-components=2 -xzf - ./evidence < ARCHIVE.tar.gz
```

Always use the archive from the same pair as the dump you restore. Putting files back into
production's own volume is an operator's decision, like any production restore.

## Restoring for real, onto a new server

The staff admin site signs in as a role of its own, `workflow_admin` or `workflow_admin_2` in turn
(`app/admin_site/db_role.py`). A role
belongs to the Postgres server, not to the database, so a backup holds that role's permissions but not
the role. On a new server, a restore that includes permissions stops with
`role "workflow_admin" does not exist` (or `workflow_admin_2`). So:

1. Restore **without permissions**, as the rehearsal and `scripts/prod_backup.sh` do:

   ```bash
   pg_restore --dbname DATABASE --no-owner --no-acl --exit-on-error ARCHIVE.dump
   ```

   The customer app works from here: it connects as the owner.
2. Deploy the admin site with `scripts/run_admin.sh`. It creates the role, sets its password from
   KeePassXC and grants its permissions again. Do this after **any** restore, on the old server too:
   until then the admin site has no permissions on the restored tables.

## Current evidence and remaining go-live work

A rehearsal of the disposable synthetic source-to-sale scenario database was performed
on 28 September 2026: 51 public tables and 584 constraints restored in 1.8 seconds,
with no network or published ports; the rehearsal container was removed. Production was not running on the development host, so no live
backup schedule was installed. Plan 0.1 remains open until production/test separation,
production scheduling, off-host retention and a real backup rehearsal are evidenced.

### Closed accounts and historical copies

Before enabling scheduled erasure, install the matching backup script and verify the worker
has all three upload volumes. Each erased closure with a null `uploads_removed_at` is pending
cleanup. The next enabled run retries it. A backup whose dump includes the erasure excludes
that tenant's directories even during retries.

Erasure does not rewrite earlier dumps or archives, including backups already in progress.
A successful backup prunes older local pairs. Drive retains historical pairs until separately
removed. Before bringing any restored copy online, reconcile later erasures against the
current closure records and remove those tenants' records and uploads again.

If erasure finishes between the dump and archiving, the file check can report missing
files. Keep the previous pair and check that the next complete run succeeds.
