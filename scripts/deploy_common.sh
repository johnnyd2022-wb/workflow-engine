#!/usr/bin/env bash
# Shared helpers for human-triggered run_prod.sh and run_test.sh.
# Sourcing only defines functions. Callers set environment-specific Docker arguments.

acquire_deploy_lock() {
    # This lock is shared across worktrees for this operator. Other users must not deploy
    # concurrently. Nothing below reads deployment secrets or changes Docker until Git passes.
    mkdir -p "$HOME/.cache/workflow-engine"
    exec 9>"$HOME/.cache/workflow-engine/${DEPLOY_ENV}-deploy.lock"
    flock -n 9 || { echo "Another ${DEPLOY_NAME} deploy is running." >&2; exit 1; }

}

check_checkout() {
    local checkout_status head_sha remote_sha
    # The build uses git archive below, so untracked/ignored workspace files cannot
    # enter the image. Tracked edits still invalidate the reviewed source commit.
    checkout_status="$(git status --porcelain --untracked-files=no)"
    [ -z "$checkout_status" ] || {
        echo "${DEPLOY_NAME} requires clean tracked files (including the index)." >&2; exit 1;
    }
    git fetch origin '+refs/heads/main:refs/remotes/origin/main'
    head_sha="$(git rev-parse HEAD)"
    remote_sha="$(git rev-parse refs/remotes/origin/main)"
    [ "$head_sha" = "$remote_sha" ] || {
        echo "${DEPLOY_NAME} requires HEAD to equal freshly fetched origin/main. Update your checkout." >&2; exit 1;
    }
    if [ -n "${1:-}" ] && [ "$head_sha" != "$1" ]; then
        echo "Checkout commit changed during the build. Run the deployment again." >&2; exit 1;
    fi
}

build_image_from_head() (
    set -euo pipefail
    local target=$1 release_image=$2 source_sha=$3 snapshot
    umask 077
    snapshot="$(mktemp -d "$HOME/.cache/workflow-engine/${DEPLOY_ENV}-build-XXXXXXXX")"
    trap 'rm -rf -- "$snapshot"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    # Docker receives exactly the approved commit. Local reports, secrets, and other
    # untracked files stay outside the build context and are never deleted.
    git archive --format=tar "$source_sha" | tar -xf - -C "$snapshot"
    docker build --target "$target" -f "$snapshot/Dockerfile.multi" -t "$release_image" "$snapshot"
)

# Full logical backup, including databases that have no Alembic metadata yet.
backup_database() (
    set -euo pipefail
    local backup_container=$1 user=$2 database=$3 directory=$4 prefix=$5 file
    [ "$(docker inspect -f '{{.State.Running}}' "$backup_container" 2>/dev/null)" = true ] || {
        echo "$backup_container is not running; start the database before deploying." >&2; exit 1;
    }
    umask 077
    mkdir -p "$directory"
    file="$(mktemp "$directory/$prefix-$(date +%Y-%m-%d-%H%M%S)-XXXXXX.dump")"
    trap 'rm -f "$file"' EXIT
    docker exec "$backup_container" pg_dump -U "$user" -Fc "$database" >"$file"
    docker exec -i "$backup_container" pg_restore -l <"$file" >/dev/null
    trap - EXIT
    echo "$file"
)

deploy_app() {
    set -euo pipefail
    : "${IMAGE:?}" "${CONTAINER:?}" "${NETWORK:?}" "${APP_PORT:?}" "${PUBLISH_ADDRESS:?}"
    candidate_created=0
    old_moved=0
    new_attempted=0
    committed=0
    # shellcheck disable=SC2329 # Invoked by the EXIT trap on the launcher shell.
    cleanup() {
        local result=$?
        trap - EXIT INT TERM
        if [ "$committed" = 0 ]; then
            if [ "$new_attempted" = 1 ]; then
                docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
            fi
            if [ "$old_moved" = 1 ] && docker container inspect "$PREVIOUS" >/dev/null 2>&1; then
                echo "Restoring previous app container (database migrations are not reversed)." >&2
                if docker rename "$PREVIOUS" "$CONTAINER" && docker start "$CONTAINER" >/dev/null; then
                    if ! wait_health "$CONTAINER" published; then
                        echo "CRITICAL: previous app failed its health check; manual recovery required." >&2
                    fi
                else
                    echo "CRITICAL: could not restore $PREVIOUS; manual recovery required." >&2
                fi
            fi
        fi
        if [ "$candidate_created" = 1 ]; then
            docker rm -f "$CANDIDATE" >/dev/null 2>&1 || true
        fi
        exit "$result"
    }
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    start_app() {
        local name=$1
        shift
        docker run -d --name "$name" "$@" --network "$NETWORK" \
            "${APP_ARGS[@]}" \
            "$IMAGE" >/dev/null
    }

    wait_health() {
        local name=$1 mode=$2
        # 60 tries, 2s apart. The deploy tests lower it: each try runs their fake docker.
        for _ in $(seq 1 "${DEPLOY_HEALTH_ATTEMPTS:-60}"); do
            # Never accept a healthy response from a different process on the host port.
            if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != true ]; then
                break
            fi
            if [ "$mode" = published ]; then
                if curl --max-time 5 -kfs "https://127.0.0.1:${HOST_PORT}/healthcheck" >/dev/null 2>&1; then
                    return 0
                fi
            elif docker exec "$name" curl --max-time 5 -kfs "https://127.0.0.1:${APP_PORT}/healthcheck" >/dev/null 2>&1; then
                return 0
            fi
            sleep 2
        done
        echo "$name did not pass its health check. Last log lines:" >&2
        docker logs --tail 40 "$name" >&2 || true
        return 1
    }

    echo "== Candidate health (existing app stays running)"
    candidate_created=1
    # No host port or restart policy: a failed candidate can never take over traffic.
    start_app "$CANDIDATE"
    wait_health "$CANDIDATE" internal
    docker rm -f "$CANDIDATE" >/dev/null
    candidate_created=0

    echo "== Port handover"
    if docker container inspect "$CONTAINER" >/dev/null 2>&1; then
        # Record intent before Docker: INT/TERM may arrive after the daemon renames it
        # but before the command returns. Cleanup reconciles whether PREVIOUS exists.
        old_moved=1
        docker rename "$CONTAINER" "$PREVIOUS"
        docker stop "$PREVIOUS" >/dev/null
    fi
    new_attempted=1
    start_app "$CONTAINER" --restart unless-stopped -p "$PUBLISH_ADDRESS"
    wait_health "$CONTAINER" published
    committed=1
    if [ "$old_moved" = 1 ]; then
        echo "Previous app retained stopped as $PREVIOUS (remove manually after acceptance)."
    fi
    echo "${DEPLOY_NAME} is up at https://127.0.0.1:${HOST_PORT} (container $CONTAINER, image $IMAGE)."
    echo "Logs: docker logs -f $CONTAINER"
}

# resolve_valkey_password TARGET: export VALKEY_PASSWORD for the shared Valkey (design review S4) if it
# can be found; leaves it empty otherwise. Never prints it.
#   test: VALKEY_PASSWORD, else VALKEY_PASSWORD_TEST (CI), else KeePassXC workflow-engine/VALKEY_PASSWORD_TEST
#         (only when a person is at a terminal or KEEPASS_PASSWORD is set: a CI job must never wait on a prompt)
#   prod: VALKEY_PASSWORD, else KeePassXC through scripts/prod_secrets.py (its VALKEY_PASSWORD_PROD entry)
resolve_valkey_password() {
    local target=$1 root exports
    root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    VALKEY_PASSWORD="${VALKEY_PASSWORD:-}"
    if [ -z "$VALKEY_PASSWORD" ] && [ "$target" = test ]; then
        VALKEY_PASSWORD="${VALKEY_PASSWORD_TEST:-}"
        if [ -z "$VALKEY_PASSWORD" ] && { [ -t 0 ] || [ -n "${KEEPASS_PASSWORD:-}" ]; }; then
            VALKEY_PASSWORD="$(cd "$root" && python3 -c 'import sys; sys.path.insert(0, "scripts"); from local_secrets import get_keepass_entry; print(get_keepass_entry(entry_name="workflow-engine/VALKEY_PASSWORD_TEST").get("Password", "").strip())' 2>/dev/null || true)"
        fi
    fi
    if [ -z "$VALKEY_PASSWORD" ] && [ "$target" = prod ]; then
        if exports="$(python3 "$root/scripts/prod_secrets.py" export 2>/dev/null)"; then
            VALKEY_PASSWORD="$(eval "$exports" && printf '%s' "${VALKEY_PASSWORD:-}")"
        fi
        unset exports
    fi
    [ "$VALKEY_PASSWORD" != PROTECTED ] || VALKEY_PASSWORD=""
    export VALKEY_PASSWORD
}

# resolve_be_cache_password TARGET: export BE_CACHE_PASSWORD for be-cache (docs/be-cache.md) if it can be
# found; leaves it empty otherwise. Never prints it. Separate from VALKEY_PASSWORD on purpose.
#   test:  BE_CACHE_PASSWORD, else BE_CACHE_PASSWORD_TEST (CI), else KeePassXC workflow-engine/BE_CACHE_PASSWORD_TEST
#   prod:  BE_CACHE_PASSWORD, else KeePassXC workflow-engine/BE_CACHE_PASSWORD_PROD
#   local: BE_CACHE_PASSWORD, else KeePassXC workflow-engine/BE_CACHE_PASSWORD_LOCAL
#   KeePassXC is asked only when a person is at a terminal or KEEPASS_PASSWORD is set (never a CI prompt).
resolve_be_cache_password() {
    local target=$1 root entry
    root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    BE_CACHE_PASSWORD="${BE_CACHE_PASSWORD:-}"
    if [ -z "$BE_CACHE_PASSWORD" ] && [ "$target" = test ]; then
        BE_CACHE_PASSWORD="${BE_CACHE_PASSWORD_TEST:-}"
    fi
    if [ -z "$BE_CACHE_PASSWORD" ] && { [ -t 0 ] || [ -n "${KEEPASS_PASSWORD:-}" ]; }; then
        entry="workflow-engine/BE_CACHE_PASSWORD_$(printf '%s' "$target" | tr '[:lower:]' '[:upper:]')"
        BE_CACHE_PASSWORD="$(cd "$root" && BE_CACHE_ENTRY="$entry" python3 -c 'import os, sys; sys.path.insert(0, "scripts"); from local_secrets import get_keepass_entry; print(get_keepass_entry(entry_name=os.environ["BE_CACHE_ENTRY"]).get("Password", "").strip())' 2>/dev/null || true)"
    fi
    # Only a single token of config-safe characters counts (anything else, PROTECTED included, is
    # noise from the lookup, not a password).
    case "$BE_CACHE_PASSWORD" in
    PROTECTED | *[!A-Za-z0-9_.~-]*) BE_CACHE_PASSWORD="" ;;
    esac
    export BE_CACHE_PASSWORD
}

# start_xero_sync_worker: (re)start the standalone Xero sync worker (wb XERO-BG-SYNC, spec
# .agents/specs/xero_sync.md) as xero-sync-$DEPLOY_ENV, from the image the app was just deployed from, with the
# app's own environment (APP_ARGS) and network. Call it after deploy_app has committed, and never let it fail
# the deploy: `start_xero_sync_worker || echo "Note: ..."`. The worker never runs migrations, and it does
# nothing while [xero_sync] enabled = false (prod ships off; only an ini change turns it on).
# The old container is stopped first (SIGTERM: it finishes or abandons the current org's run; a run it
# abandons is requeued by the next worker once the old heartbeat goes stale).
start_xero_sync_worker() {
    : "${IMAGE:?}" "${NETWORK:?}" "${DEPLOY_ENV:?}"
    local name="xero-sync-${DEPLOY_ENV}"
    if docker container inspect "$name" >/dev/null 2>&1; then
        docker stop "$name" >/dev/null 2>&1 || true
        docker rm "$name" >/dev/null 2>&1 || return 1
    fi
    docker run -d --name "$name" --restart unless-stopped --network "$NETWORK" \
        --security-opt no-new-privileges:true \
        --health-cmd 'uv run workflow xero health' \
        --health-interval 60s --health-timeout 30s --health-retries 3 --health-start-period 90s \
        "${APP_ARGS[@]}" \
        "$IMAGE" uv run workflow xero worker >/dev/null || return 1 # set -e is off under the caller's `||`
    echo "Started $name (the Xero sync worker; [xero_sync] enabled in app/config/${DEPLOY_ENV}.ini decides whether it syncs)."
}
