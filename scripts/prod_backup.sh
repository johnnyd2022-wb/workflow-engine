#!/usr/bin/env bash
# Daily production backup: the database and the files people upload. Each is checked, then
# copied to Google Drive.
#
#   scripts/prod_backup.sh             back up, check, upload, tidy up
#   scripts/prod_backup.sh --no-upload the same without the Google Drive copy
#
# It is self-contained on purpose (Docker and gam only, no KeePassXC, nothing else from the
# repository), so cron can run an installed copy whatever branch the checkout is on:
#
#   install -m 755 scripts/prod_backup.sh ~/biz-e_db_backups.sh
#   10 18 * * *  /home/johnny/biz-e_db_backups.sh >> /home/johnny/db-backups/biz-e_db_backups.log 2>&1
#
# What a run does, stopping at the first failure:
#   1. full pg_dump (custom format) to ~/db-backups/workflow-engine-prod/
#   2. restores that dump into the database `workflow-engine-restored`, beside production in
#      the same container, replacing the previous day's copy, and checks it holds the same
#      organisations, users and schema version. That copy stays until the next run, so
#      yesterday's data can be looked at without touching production:
#        biz-e-restored            (scripts/restored_db.sh)
#   3. uploads the dump to the Google Drive folder biz-e_db_backups, as the existing
#      Whistlebird backups are (gam, johnny@whistlebird.co.nz)
#   4. archives the uploaded files (NP3 evidence, process documents, the staff admin site's
#      documents), which are on Docker volumes and not in the database. Production's volumes
#      are only ever mounted read-only. Every file is compared with its copy in the archive
#   5. checks the pair: unpacks the archive and looks in it for every file the restored
#      database lists, by path, size and checksum, and reports the ones that are not there
#   6. uploads that archive to the same Drive folder
#   7. removes older local copies: only the latest pair stays on this machine, Drive keeps
#      them all. Skipped when step 5 finds something missing
#
# The dump and its files carry the same time in their names; restore them as a pair. The files
# are archived after the dump, so a restored database never points at a file that was
# uploaded in between. To put them back: docs/database-recovery.md, "Uploaded files".
#
# The dump holds everything in production, including password hashes, and the archive holds
# signed contracts. Both are as sensitive as the database; the Drive folder inherits the
# Whistlebird folder's sharing.
set -euo pipefail
umask 077

CONTAINER=workflow-engine-prod-db
DB_NAME=workflow-engine
DB_USER=workflow_rw
RESTORED_DB=workflow-engine-restored
BACKUP_DIR="${PROD_DB_BACKUP_DIR:-$HOME/db-backups/workflow-engine-prod}"
GAM="${GAM:-$HOME/bin/gam/gam}"
EVIDENCE_VOLUME=workflow-engine-prod-evidence
PROCESS_DOCS_VOLUME=workflow-engine-prod-process-docs
ADMIN_DOCUMENTS_VOLUME=workflow-engine-admin-documents
DRIVE_USER=johnny@whistlebird.co.nz
DRIVE_FOLDER_ID=14xgWF8Aw46OiQH1zkdV0vnnZeuyINtL2 # Whistlebird/biz-e_db_backups

# cron does not read ~/.bashrc, where this is set for interactive shells. Without it the
# docker client is newer than this machine's Docker engine accepts and every call fails.
export DOCKER_API_VERSION="${DOCKER_API_VERSION:-1.43}"

NO_UPLOAD=""
[ "${1:-}" != "--no-upload" ] || NO_UPLOAD=1

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }
fail() { log "FAILED: $*" >&2; exit 1; }
sql() { docker exec "$CONTAINER" psql -U "$DB_USER" -d "$1" -v ON_ERROR_STOP=1 -Atc "$2"; }
# What must survive a restore: the schema version and how much is in the tables that matter.
fingerprint() {
    sql "$1" "select (select version_num from alembic_version) || ' orgs=' || (select count(*) from organisations)
              || ' users=' || (select count(*) from users) || ' audit=' || (select count(*) from audit_logs)"
}

docker version >/dev/null 2>&1 || fail "cannot talk to Docker: $(docker version 2>&1 | tail -1)"
[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" = "true" ] || fail "$CONTAINER is not running"
mkdir -p "$BACKUP_DIR"
stamp="$(date +%Y-%m-%d-%H%M%S)"
file="$BACKUP_DIR/workflow-engine-prod-$stamp.dump"
files_archive="$BACKUP_DIR/workflow-engine-prod-$stamp.files.tar.gz"

log "Dumping $DB_NAME"
docker exec "$CONTAINER" pg_dump -U "$DB_USER" -Fc "$DB_NAME" >"$file" || fail "pg_dump"
[ -s "$file" ] || fail "the dump is empty"

log "Restoring into $RESTORED_DB"
live="$(fingerprint "$DB_NAME")"
docker exec "$CONTAINER" dropdb -U "$DB_USER" --if-exists --force "$RESTORED_DB" 2>/dev/null
docker exec "$CONTAINER" createdb -U "$DB_USER" "$RESTORED_DB"
docker exec -i "$CONTAINER" pg_restore -U "$DB_USER" -d "$RESTORED_DB" --no-owner --no-acl --exit-on-error <"$file" \
    || fail "the dump does not restore"
restored="$(fingerprint "$RESTORED_DB")"
# Production keeps taking writes during the dump, so only the audit count may have moved on.
[ "${restored% audit=*}" = "${live% audit=*}" ] || fail "restored copy differs: live [$live], restored [$restored]"
# Recorded on the database itself, for `biz-e-restored status`.
sql postgres "comment on database \"$RESTORED_DB\" is 'Restored $(date '+%Y-%m-%d %H:%M %Z') from $(basename "$file")'" >/dev/null
log "Restore verified: $restored ($(du -h "$file" | cut -f1))"

upload() { # upload FILE
    [ "$NO_UPLOAD" = "" ] || { log "Upload skipped"; return; }
    [ -x "$GAM" ] || fail "gam not found at $GAM"
    log "Uploading $(basename "$1") to Google Drive"
    "$GAM" user "$DRIVE_USER" add drivefile localfile "$1" parentid "$DRIVE_FOLDER_ID" || fail "the Google Drive upload"
}
# The database goes first, so trouble with the files never costs us its copy.
upload "$file"

log "Archiving uploaded files"
mounts=()
for pair in "evidence:$EVIDENCE_VOLUME" "process_docs:$PROCESS_DOCS_VOLUME" "admin_documents:$ADMIN_DOCUMENTS_VOLUME"; do
    volume="${pair#*:}"
    # `docker run -v` would create a missing volume and back up nothing, so look first.
    if docker volume inspect "$volume" >/dev/null 2>&1; then
        mounts+=(-v "$volume:/files/${pair%%:*}:ro")
    elif [ "$volume" = "$ADMIN_DOCUMENTS_VOLUME" ]; then
        log "No $volume yet: the production admin site has not been started"
    else
        fail "the volume $volume does not exist"
    fi
done
# The database container's own image: already here, and it has tar.
image="$(docker inspect -f '{{.Image}}' "$CONTAINER")"
in_files() { docker run --rm -i --network none --user 0 --entrypoint bash "${mounts[@]}" "$@"; }
# Even failed cleanup must not put erased tenants into fresh backups.
erased="$(sql "$RESTORED_DB" "select distinct org_id from org_closures where status = 'erased'; select 'complete'")" ||
    fail "reading erased organisations"
# docker exec can lose stdout even on success. Require a terminator even for zero rows.
case "$erased" in
    complete) erased="" ;;
    *$'\n'complete) erased="${erased%$'\n'complete}" ;;
    *) fail "incomplete list of erased organisations" ;;
esac
started="$(date +%s.%N)"
# tar exits 1 when a file changes or goes while it reads; the comparison below is what decides.
in_files "$image" -c '
    set -eu
    while read -r id; do
        [ -n "$id" ] || continue
        for volume in evidence process_docs admin_documents; do
            echo "./$volume/$id"
        done
    done >/list
    tar -C /files --exclude-from=/list --numeric-owner -czf - . || [ $? -eq 1 ]' <<<"$erased"  >"$files_archive.partial" ||
    fail "archiving the uploaded files"
# Prints path|size|sha256 for every file in the archive.
archived="$(in_files "$image" -c '
    set -euo pipefail
    mkdir /copy && tar -C /copy -xzf -
    cd /files
    declare -A excluded=()
    while read -r id; do
        [ -z "$id" ] || excluded[$id]=1
    done <<<"$2"
    # Files that arrived after the archive was started are in the next one.
    find . -type f ! -newerct "@$1" -print0 >/list
    while IFS= read -r -d "" name; do
        tenant=${name#./*/}
        tenant=${tenant%%/*}
        if [[ -n "${excluded[$tenant]:-}" ]]; then
            [ ! -e "/copy/$name" ] || exit 1
            continue
        fi
        [ -e "$name" ] || continue
        cmp -s "$name" "/copy/$name" || { echo "not in the archive as it is on disk: $name" >&2; exit 1; }
    done </list
    cd /copy
    find . -type f -print0 >/list
    while IFS= read -r -d "" name; do
        printf "%s|%s|%s\n" "${name#./}" "$(stat -c %s "$name")" "$(sha256sum <"$name" | cut -c1-64)"
    done </list' _ "$started" "$erased" <"$files_archive.partial")" || fail "the archive does not match the uploaded files"
mv "$files_archive.partial" "$files_archive"
log "Archive verified: $(printf '%s' "$archived" | grep -c '|' || true) files ($(du -h "$files_archive" | cut -f1))"

# What the dump says should be there, read from the copy just restored from it. The paths are the
# app's own (tests/test_prod_backup.py). Process documents have no checksum on record.
listed="$(sql "$RESTORED_DB" "
    select 'evidence/' || org_id || '/np3-' || record_id || '/' || storage_name, file_size, checksum_sha256
      from compliance_record_files
    union all select 'evidence/' || storage_path, file_size, checksum_sha256
      from execution_evidence where evidence_status = 'active'
    union all select 'process_docs/' || storage_path, file_size, null
      from process_step_documents where storage_path is not null and deleted_at is null
    union all select 'admin_documents/' || org_id || '/' || stored_name, size_bytes, sha256
      from admin_org_documents")" || fail "reading the list of uploaded files from the restored copy"
gaps="$(awk -F'|' '
    FILENAME == ARGV[1] { if (NF == 3) { size[$1] = $2; sum[$1] = $3 }; next }
    NF != 3 { next }
    !($1 in sum) { print "missing: " $1; next }
    ($2 != "" && $2 != size[$1]) || ($3 != "" && $3 != sum[$1]) { print "not the file that was uploaded: " $1 }
' <(printf '%s\n' "$archived") <(printf '%s\n' "$listed"))"
expected="$(printf '%s' "$listed" | grep -c '|' || true)"
if [ -z "$gaps" ]; then
    log "Pair verified: all $expected files the database lists are in the archive"
else
    log "PROBLEM: $(printf '%s\n' "$gaps" | wc -l) of the $expected files the database lists are not in the archive:"
    printf '%s\n' "$gaps"
fi
upload "$files_archive"

# The backup is complete and saved, but the status says something needs looking at. Older copies
# stay on this machine: one of them may hold the file that is gone.
[ -z "$gaps" ] || fail "uploaded files are missing from production (listed above). Saved $file and $files_archive, and kept the older copies"

# Only reached once both are checked and (unless skipped) uploaded.
find "$BACKUP_DIR" -name 'workflow-engine-prod-*.dump' ! -newer "$file" ! -samefile "$file" -delete
find "$BACKUP_DIR" -name 'workflow-engine-prod-*.files.tar.gz*' ! -newer "$files_archive" ! -samefile "$files_archive" -delete
log "Done: $file and $files_archive"
