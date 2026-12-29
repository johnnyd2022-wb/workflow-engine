#!/usr/bin/env bash
# Shared helpers for human-triggered run_prod.sh and run_test.sh.
# Sourcing only defines functions. Callers set environment-specific Docker arguments.

# ini_value FILE SECTION KEY -> the value of KEY in [SECTION], or nothing.
ini_value() {
    awk -v section="[$2]" -v key="$3" '
        /^[[:space:]]*\[/ { line = $0; gsub(/[[:space:]]/, "", line); in_section = (line == section); next }
        in_section && /^[[:space:]]*[#;]/ { next }
        in_section {
            split($0, kv, "=")
            name = kv[1]; gsub(/[[:space:]]/, "", name)
            if (name == key) {
                value = substr($0, index($0, "=") + 1)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
                print value
                exit
            }
        }' "$1"
}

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

# The image CI built from this commit and promoted after it passed on test (promote_test_stable), as an image ID so
# that nothing can move the tag under a running deploy. CI uses this host's Docker, so it is normally here already.
released_image() {
    local reference="$REGISTRY_IMAGE/$1:prod-${2:0:8}" source_sha=$2 revision
    docker image inspect "$reference" >/dev/null 2>&1 || docker pull "$reference" >&2 || {
        echo "No $reference. CI makes it once this commit has passed on test; is main's pipeline finished?" >&2
        return 1
    }
    revision="$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$reference")"
    [ "$revision" = "$source_sha" ] || {
        echo "$reference was built from '$revision', not from $source_sha." >&2
        return 1
    }
    docker image inspect -f '{{.Id}}' "$reference"
}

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

# The handover, shared by deploy_app and run_mcp.sh. Both set CONTAINER, PREVIOUS and old_moved=0, run with set -e,
# and in their cleanup put PREVIOUS back when previous_kept says so.
# set_aside_running: rename the running container to PREVIOUS and stop it, or do nothing if there isn't one.
set_aside_running() {
    # A list, not an inspect: if Docker fails here the deploy stops, where a failed inspect would look like "nothing
    # is running". The new container's name would then clash, and cleanup would remove the running one.
    local running
    running="$(docker ps -aqf "name=^${CONTAINER}\$")" || {
        echo "Docker isn't answering, so this deploy stopped. $CONTAINER was left as it was." >&2
        return 1
    }
    [ -n "$running" ] || return 0
    # Record intent before Docker: INT/TERM may arrive after the daemon renames it
    # but before the command returns. Cleanup asks previous_kept whether PREVIOUS exists.
    old_moved=1
    docker rename "$CONTAINER" "$PREVIOUS"
    docker stop "$PREVIOUS" >/dev/null
}

# previous_kept: whether there is a container to put back. If Docker won't say, assume so: trying in vain only prints
# a warning, while not trying would leave nothing running and say nothing.
previous_kept() {
    local found
    [ "$old_moved" = 1 ] || return 1
    found="$(docker ps -aqf "name=^${PREVIOUS}\$" 2>/dev/null)" || return 0
    [ -n "$found" ]
}

deploy_app() {
    set -euo pipefail
    local -a web_only_args=("$@")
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
            if previous_kept; then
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
            "${APP_ARGS[@]}" "${web_only_args[@]}" \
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
    set_aside_running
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

# retired_key VALUE: true when VALUE is one of the keys that used to be committed to this repository
# (app/utils/config_loader.py RETIRED_KEY_DIGESTS). Compared by SHA-256 so the values are not in the source.
retired_key() {
    local digest
    digest="$(printf '%s' "$1" | sha256sum | cut -c1-64)"
    [ "$digest" = 78a6c76148cb9a58742db50123c5c63dde01cdcadb51683eaad0dc44ae9569b9 ] ||
        [ "$digest" = 0c12d4de7dcc875ee8fda14372d6edaa123f0c835d3c977d26b63a34d569f21b ]
}

# resolve_encryption_keys test: export the keys that seal Xero tokens and 2FA backup codes at rest
# (XERO_TOKEN_ENCRYPTION_KEY, BACKUP_CODE_ENCRYPTION_KEY) and list them, by name, in ENCRYPTION_KEY_ARGS
# for the app's `docker run`. Each comes from NAME, else NAME_TEST (CD: a protected CI/CD variable), else
# KeePassXC workflow-engine/NAME_TEST (a deploy from this host with KeePassXC unlocked). NAME_PREVIOUS (or
# NAME_PREVIOUS_TEST), when set, is passed too: an old key that still opens stored values while
# `workflow rotate-encryption-keys` re-seals them. Returns 1, naming the key, when one is missing, short or
# retired, so call it before anything touches the running app. Never prints a key.
resolve_encryption_keys() {
    local target=$1 root name scoped value previous
    local suffix="${target^^}"
    root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    ENCRYPTION_KEY_ARGS=()
    for name in XERO_TOKEN_ENCRYPTION_KEY BACKUP_CODE_ENCRYPTION_KEY; do
        scoped="${name}_${suffix}"
        value="${!name:-${!scoped:-}}"
        if [ -z "$value" ] && { [ -t 0 ] || [ -n "${KEEPASS_PASSWORD:-}" ]; }; then
            value="$(cd "$root" && python3 -c 'import sys; sys.path.insert(0, "scripts"); from local_secrets import get_keepass_entry; print(get_keepass_entry(entry_name=sys.argv[1]).get("Password", "").strip())' "workflow-engine/$scoped" 2>/dev/null || true)"
        fi
        if [ "$value" = PROTECTED ] || [ "${#value}" -lt 32 ] || retired_key "$value"; then
            echo "A strong $name is required before deploying $target: set $scoped (a protected CI/CD variable) or run scripts/test_secrets.py init." >&2
            return 1
        fi
        printf -v "$name" '%s' "$value"
        export "${name?}"
        ENCRYPTION_KEY_ARGS+=(-e "$name")
        scoped="${name}_PREVIOUS_${suffix}"
        previous="${name}_PREVIOUS"
        value="${!previous:-${!scoped:-}}"
        if [ -n "$value" ]; then
            printf -v "$previous" '%s' "$value"
            export "${previous?}"
            ENCRYPTION_KEY_ARGS+=(-e "$previous")
        fi
    done
    unset value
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

# resolve_pulse_settings TARGET: export what Pulse, the real-time service (services/pulse/README.md), and the app's
# side of it need. Never prints a secret.
#   PULSE_TICKET_SECRET  the HMAC key both share: PULSE_TICKET_SECRET, else (test) PULSE_TICKET_SECRET_TEST, the
#                        CI/CD variable. Emptied unless it is at least 32 bytes (Pulse refuses to start on less) and
#                        not GitLab's PROTECTED placeholder.
#   PULSE_DATABASE_URL   the DSN for Pulse's one LISTEN connection: PULSE_DATABASE_URL, else PULSE_DATABASE_URL_TEST.
#   PULSE_PUBLIC_URL     the browser-facing origin the app hands out: PULSE_PUBLIC_URL, else [realtime] public_url
#                        in app/config/<target>.ini.
resolve_pulse_settings() {
    local target=$1 root
    root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    PULSE_TICKET_SECRET="${PULSE_TICKET_SECRET:-}"
    PULSE_DATABASE_URL="${PULSE_DATABASE_URL:-}"
    if [ "$target" = test ]; then
        PULSE_TICKET_SECRET="${PULSE_TICKET_SECRET:-${PULSE_TICKET_SECRET_TEST:-}}"
        PULSE_DATABASE_URL="${PULSE_DATABASE_URL:-${PULSE_DATABASE_URL_TEST:-}}"
    fi
    if [ "$PULSE_TICKET_SECRET" = PROTECTED ] || [ "${#PULSE_TICKET_SECRET}" -lt 32 ]; then
        PULSE_TICKET_SECRET=""
    fi
    [ "$PULSE_DATABASE_URL" != PROTECTED ] || PULSE_DATABASE_URL=""
    PULSE_PUBLIC_URL="${PULSE_PUBLIC_URL:-$(ini_value "$root/app/config/${target}.ini" realtime public_url)}"
    export PULSE_TICKET_SECRET PULSE_DATABASE_URL PULSE_PUBLIC_URL
}

# start_pulse: (re)start Pulse as pulse-$DEPLOY_ENV from IMAGE, on NETWORK, listening on :8090 inside the container
# (the README's port, reachable as pulse-$DEPLOY_ENV:8090 on the network) and published on 127.0.0.1:HOST_PORT for
# the Cloudflare tunnel, which reaches the host's services through host.docker.internal. Needs PULSE_TICKET_SECRET
# and PULSE_DATABASE_URL (resolve_pulse_settings) and ALLOWED_ORIGINS; both secrets go in by name, never on the
# command line. /metrics stays on the container's own loopback.
# Pulse is optional: call it as `start_pulse || echo "Note: ..."`. Real time is an enhancement, every page polls
# without it, so it must never fail a deploy or roll an app back. A Pulse that does not pass /healthz is removed
# rather than left crash-looping. The old container is stopped first (SIGTERM: streams get pulse.shutdown and the
# browsers reconnect, or poll, a moment later).
start_pulse() {
    : "${IMAGE:?}" "${NETWORK:?}" "${DEPLOY_ENV:?}" "${HOST_PORT:?}" "${ALLOWED_ORIGINS:?}"
    local name="pulse-${DEPLOY_ENV}"
    if docker container inspect "$name" >/dev/null 2>&1; then
        docker stop -t 15 "$name" >/dev/null 2>&1 || true
        docker rm "$name" >/dev/null 2>&1 || return 1
    fi
    docker run -d --name "$name" --restart unless-stopped --network "$NETWORK" \
        -p "127.0.0.1:${HOST_PORT}:8090" \
        --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        -e PULSE_TICKET_SECRET -e PULSE_DATABASE_URL \
        -e PULSE_ALLOWED_ORIGINS="$ALLOWED_ORIGINS" \
        -e PULSE_TRUST_CF_HEADER=true \
        "$IMAGE" >/dev/null || return 1 # set -e is off under the caller's `||`
    # The image has no shell or curl: its own binary is the probe (GET /healthz on :8090).
    for _ in $(seq 1 "${PULSE_HEALTH_ATTEMPTS:-30}"); do
        if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != true ]; then
            break
        fi
        if docker exec "$name" /pulse -healthcheck >/dev/null 2>&1; then
            echo "Started $name on 127.0.0.1:${HOST_PORT} ([realtime] enabled in app/config/${DEPLOY_ENV}.ini decides whether pages use it)."
            # /healthz is up even while the LISTEN connection is not (/readyz is the one that says so, and the image
            # cannot probe it). Pulse retries the database on its own, so a slow or wrong DSN is a warning, not a
            # failure: until it listens, it delivers nothing and pages poll.
            for _ in $(seq 1 "${PULSE_HEALTH_ATTEMPTS:-30}"); do
                # grep -c, not grep -q: under the caller's pipefail, grep -q exits at the first match and a longer
                # log dies of SIGPIPE, so the pipeline fails even though the line is there.
                if docker logs "$name" 2>&1 | grep -c '"event":"pulse_bus_listening"' >/dev/null; then
                    echo "$name is listening for events."
                    return 0
                fi
                sleep "${PULSE_HEALTH_INTERVAL:-2}"
            done
            echo "Warning: $name is up but not listening to the database yet (check PULSE_DATABASE_URL: host, database, and a URL-encoded password). It keeps retrying; pages poll meanwhile." >&2
            return 0
        fi
        sleep "${PULSE_HEALTH_INTERVAL:-2}"
    done
    echo "$name did not pass its health check. Last log lines:" >&2
    docker logs --tail 20 "$name" >&2 || true
    docker rm -f "$name" >/dev/null 2>&1 || true
    return 1
}
