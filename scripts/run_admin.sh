#!/usr/bin/env bash
# Build and (re)start an admin site on this machine.
#
#   scripts/run_admin.sh            the TEST admin site: admin-test.biz-e.app, test database
#   scripts/run_admin.sh test       the same, said out loud
#   ADMIN_PUBLIC_URL=https://admin.biz-e.app scripts/run_admin.sh prod
#                                   the PRODUCTION admin site, production database
#
# Either way the admin site is its own container from the same code (Dockerfile.multi target
# `admin`), listening on loopback only; the Cloudflare tunnel connects to it there. It runs no
# migrations: the database it points at must already be at the current schema.
#
#   target   container                    port   database                       documents volume
#   test     workflow-engine-admin-test   8020   workflow-engine-test (:8401)   workflow-engine-admin-test-documents
#   prod     workflow-engine-admin        8021   workflow-engine-prod-db        workflow-engine-admin-documents
#
# Like run_prod.sh, it deploys only clean tracked files at freshly fetched origin/main, and builds
# the image from a `git archive` of that commit, so untracked local files never enter it.
#
# The site has a database login of its own, which may use only the tables listed in
# app/admin_site/db_role.py. There are two, workflow_admin and workflow_admin_2, used in turn:
#
#   1. as the database owner, set up the one the running site is NOT using;
#   2. check it from the new image, and start the new site beside the old one to see that it works;
#   3. swap them. If the new site fails here, or this script is stopped, the old one is started again;
#   4. once the new site answers, set the old one aside for good, switch its login off and remove it.
#
# The running site's login is never touched before step 4, so a deploy that fails or is stopped leaves it
# working. A container named -previous can always be started again. One named -discarded can't: its login is off. If the script is killed outright (or the machine restarts), run it again: it first puts the old
# site back, or finishes step 4. The site itself never gets the owner's password.
#
# Secrets come from KeePassXC, never from a file. Each site gets its database password, its
# own session key, the admin Google client and the 2FA backup-code key (test: the same KeePassXC
# entry the test app uses, workflow-engine/BACKUP_CODE_ENCRYPTION_KEY_TEST).
set -euo pipefail

TARGET="${1:-test}"
IMAGE=workflow-engine:admin
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
case "$TARGET" in test|prod) ;; *) echo "Usage: scripts/run_admin.sh [test|prod]" >&2; exit 2 ;; esac

# shellcheck source=scripts/deploy_common.sh
source "$repo_root/scripts/deploy_common.sh"
DEPLOY_ENV="admin-$TARGET"
DEPLOY_NAME="The $TARGET admin site deploy"
acquire_deploy_lock

echo "== Checkout"
check_checkout
source_sha="$(git rev-parse HEAD)"

keepass() { # keepass ENTRY -> its password on stdout
    python3 -c 'import sys; sys.path.insert(0, "scripts"); from local_secrets import get_keepass_entry; print(get_keepass_entry(entry_name=sys.argv[1]).get("Password", "").strip())' "$1"
}

echo "== Secrets ($TARGET)"
case "$TARGET" in
test)
    CONTAINER=workflow-engine-admin-test
    HOST_PORT="${ADMIN_HOST_PORT:-8020}"
    PUBLIC_URL="${ADMIN_PUBLIC_URL:-https://admin-test.biz-e.app}"
    DOCUMENTS_VOLUME=workflow-engine-admin-test-documents
    export ADMIN_CUSTOMER_APP_URL="${ADMIN_CUSTOMER_APP_URL:-https://test.biz-e.app}"
    export POSTGRES_PASSWORD="${POSTGRES_PASSWORD_TEST:-$(keepass workflow-engine/workflow-engine-test-db)}"
    export ADMIN_DB_PASSWORD="${ADMIN_DB_PASSWORD_TEST:-$(keepass workflow-engine/ADMIN_DB_PASSWORD_TEST)}"
    # Its own session key, derived from the test app's so there is nothing extra to provision.
    export ADMIN_FLASK_SECRET_KEY="$(keepass workflow-engine/FLASK_SECRET_KEY_TEST | python3 -c 'import hashlib, sys; print(hashlib.sha256(b"admin-site:" + sys.stdin.read().strip().encode()).hexdigest())')"
    export ADMIN_GOOGLE_CLIENT_ID="$(keepass workflow-engine/ADMIN_GOOGLE_CLIENT_ID)"
    export ADMIN_GOOGLE_CLIENT_SECRET="$(keepass workflow-engine/ADMIN_GOOGLE_CLIENT_SECRET)"
    # Staff read out 2FA backup codes, so the site needs the key the test app seals them with.
    resolve_encryption_keys test
    REQUIRED=(POSTGRES_PASSWORD ADMIN_DB_PASSWORD ADMIN_FLASK_SECRET_KEY ADMIN_GOOGLE_CLIENT_ID
        ADMIN_GOOGLE_CLIENT_SECRET BACKUP_CODE_ENCRYPTION_KEY)
    # The test database is published on the host; test.ini reaches it at host.docker.internal:8401.
    NETWORK=bridge
    RUN_ARGS=(-e ENVIRONMENT=test --add-host=host.docker.internal:host-gateway "${ENCRYPTION_KEY_ARGS[@]}")
    ;;
prod)
    CONTAINER=workflow-engine-admin
    HOST_PORT="${ADMIN_HOST_PORT:-8021}"
    PUBLIC_URL="${ADMIN_PUBLIC_URL:?Set ADMIN_PUBLIC_URL to the hostname the production admin site is reached on.}"
    DOCUMENTS_VOLUME=workflow-engine-admin-documents
    export ADMIN_CUSTOMER_APP_URL="${ADMIN_CUSTOMER_APP_URL:-https://biz-e.app}"
    eval "$(python3 scripts/prod_secrets.py export --scope admin)"
    export BACKUP_CODE_ENCRYPTION_KEY="${BACKUP_CODE_ENCRYPTION_KEY:-}"
    REQUIRED=(POSTGRES_PASSWORD ADMIN_DB_PASSWORD ADMIN_FLASK_SECRET_KEY ADMIN_GOOGLE_CLIENT_ID
        ADMIN_GOOGLE_CLIENT_SECRET BACKUP_CODE_ENCRYPTION_KEY)
    scripts/prod_db.sh up
    NETWORK=workflow-engine-prod
    RUN_ARGS=(-e ENVIRONMENT=prod -e BACKUP_CODE_ENCRYPTION_KEY)
    ;;
*)
    echo "Usage: scripts/run_admin.sh [test|prod]" >&2
    exit 2
    ;;
esac
for name in "${REQUIRED[@]}"; do
    [ -n "${!name:-}" ] || {
        echo "Missing $name. The running admin site was not touched." >&2
        [ "$name" != ADMIN_DB_PASSWORD ] || echo "Create it with: python3 scripts/${TARGET}_secrets.py init" >&2
        exit 1
    }
    export "${name?}"
done
# Where Google sends people back to. Must match the hostname the site is reached on and be
# registered on the Google client.
export ADMIN_GOOGLE_REDIRECT_URI="${PUBLIC_URL}/auth/google/callback"
echo "Google redirect URI: $ADMIN_GOOGLE_REDIRECT_URI"
export APP_VERSION="$(git rev-parse --short "$source_sha")"

# Fixed names, so that a run can find what a killed one left behind.
CANDIDATE="$CONTAINER-candidate"
PREVIOUS="$CONTAINER-previous"
DISCARDED="$CONTAINER-discarded"

# Docker failing to answer is not "no such container", or "not running": guessing could remove a working site or
# change its login.
no_answer() { echo "Docker isn't answering, so this deploy stopped. Any running admin site was left as it is." >&2; exit 1; }

exists() {
    local found
    found="$(docker ps -aqf "name=^$1\$")" || no_answer
    [ -n "$found" ]
}

site_answers() {
    local running
    for _ in $(seq 1 "${DEPLOY_HEALTH_ATTEMPTS:-60}"); do
        if running="$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)"; then
            [ "$running" = true ] || return 1
            ! curl --max-time 5 -kfs "https://127.0.0.1:${HOST_PORT}/healthcheck" >/dev/null 2>&1 || return 0
        fi
        sleep 2
    done
    [ -n "$running" ] || no_answer
    return 1
}

# The previous container exists only while a deploy is swapping the sites, so finding one means the last run was
# killed there. Before anything else, get back to one working site.
if exists "$CANDIDATE"; then docker rm -f "$CANDIDATE" >/dev/null; fi
# Its login is, or was about to be, switched off, so it is never started again.
if exists "$DISCARDED"; then
    docker rm -f "$DISCARDED" >/dev/null || {
        echo "The old container $DISCARDED can't be removed, so this deploy stopped. Any running admin site was left as it is." >&2
        exit 1
    }
fi
if exists "$PREVIOUS"; then
    echo "== The last deploy was cut off"
    if exists "$CONTAINER" && site_answers; then
        echo "Its new site works. Removing the one it replaced."
        docker rm -f "$PREVIOUS" >/dev/null
    else
        echo "Putting the site it was replacing back."
        if exists "$CONTAINER"; then docker rm -f "$CONTAINER" >/dev/null; fi
        docker rename "$PREVIOUS" "$CONTAINER"
        docker start "$CONTAINER" >/dev/null
        site_answers || echo "Warning: that site isn't answering either. Carrying on with this deploy." >&2
    fi
fi

echo "== Build"
build_image_from_head admin "$IMAGE" "$source_sha"
# Catch edits or a newer main arriving during the build before replacing the site.
check_checkout "$source_sha"

echo "== Database login"
# Passwords are handed over by name, so they never appear in a command line or in this output.
not_replaced() { echo "The admin site was not replaced. If one was running, it still is, unchanged: $1" >&2; exit 1; }
# Only this one setting is read from the running site's environment, never its passwords.
in_use=""
if exists "$CONTAINER"; then
    in_use="$(docker inspect -f '{{range .Config.Env}}{{if ge (len .) 13}}{{if eq (slice . 0 13) "BIZE_DB_USER="}}{{slice . 13}}{{end}}{{end}}{{end}}' "$CONTAINER")"
fi
case "$in_use" in
workflow_admin) LOGIN=workflow_admin_2 OLD_LOGIN=workflow_admin ;;
*) LOGIN=workflow_admin OLD_LOGIN=workflow_admin_2 ;;
esac
docker run --rm --network "$NETWORK" "${RUN_ARGS[@]}" -e POSTGRES_PASSWORD -e ADMIN_DB_PASSWORD "$IMAGE" \
    uv run workflow admin-db-role apply --role "$LOGIN" || not_replaced "the new one's login could not be set up."
# From here on, only the site's own login. The owner's password stays in this shell, for the last step.
owner_password="$POSTGRES_PASSWORD"
export BIZE_DB_USER="$LOGIN" POSTGRES_PASSWORD="$ADMIN_DB_PASSWORD"
unset ADMIN_DB_PASSWORD
docker run --rm --network "$NETWORK" "${RUN_ARGS[@]}" -e BIZE_DB_USER -e POSTGRES_PASSWORD "$IMAGE" \
    uv run workflow admin-db-role check || not_replaced "the new one can't use its own login."

echo "== Admin site ($TARGET)"
docker volume create "$DOCUMENTS_VOLUME" >/dev/null
APP_PORT=8020
PUBLISH_ADDRESS="127.0.0.1:${HOST_PORT}:${APP_PORT}"
APP_ARGS=("${RUN_ARGS[@]}"
    -e BIZE_DB_USER -e POSTGRES_PASSWORD -e ADMIN_FLASK_SECRET_KEY
    -e ADMIN_GOOGLE_CLIENT_ID -e ADMIN_GOOGLE_CLIENT_SECRET -e ADMIN_GOOGLE_REDIRECT_URI
    -e ADMIN_CUSTOMER_APP_URL -e APP_VERSION
    -e ADMIN_DOCUMENTS_ROOT=/data/admin_documents -v "${DOCUMENTS_VOLUME}:/data/admin_documents")
# Checks the new site beside the old one, swaps them, and starts the old one again if the new one fails or this
# script is stopped (scripts/deploy_common.sh).
deploy_app

echo "== Switch the old login off"
# The new site is live. Finish even if someone presses Ctrl-C: stopping here would leave the old login usable.
trap '' INT TERM
if [ "$old_moved" = 1 ]; then
    # Renamed before its login goes: while it is called -previous, this script or a person may start it again.
    docker rename "$PREVIOUS" "$DISCARDED" || {
        echo "The new admin site is up, but the old container $PREVIOUS could not be set aside, so its database login" >&2
        echo "$OLD_LOGIN is still on and may have wider permissions than it should. Run this script again." >&2
        exit 1
    }
fi
POSTGRES_PASSWORD="$owner_password" docker run --rm --network "$NETWORK" "${RUN_ARGS[@]}" -e POSTGRES_PASSWORD "$IMAGE" \
    uv run workflow admin-db-role retire --role "$OLD_LOGIN" || {
    echo "The new admin site is up, but the old database login $OLD_LOGIN could not be switched off, so it may still" >&2
    echo "have wider permissions than it should. Fix what the message above names and run this script again." >&2
    exit 1
}
if [ "$old_moved" = 1 ]; then
    docker rm -f "$DISCARDED" >/dev/null || {
        echo "The new admin site is up, but the old container $DISCARDED could not be removed. Run this script again." >&2
        exit 1
    }
    echo "Removed the old container."
fi
echo "The $TARGET admin site is public at $PUBLIC_URL and signs in to the database as $LOGIN."
