#!/usr/bin/env bash
# be-cache: the Valkey that holds ONLY disposable cached values (wb PERF-CACHE, docs/be-cache.md).
# Deliberately separate from scripts/run_valkey.sh's valkey-<target>, which holds rate-limit counts:
# cache memory pressure, eviction, a flush or an outage here must never touch sign-in limits.
#
#   scripts/run_be_cache.sh            the TEST instance (be-cache-test)
#   scripts/run_be_cache.sh test       the same, said out loud
#   scripts/run_be_cache.sh prod       the PRODUCTION instance (be-cache-prod)
#   scripts/run_be_cache.sh local      a developer instance (be-cache-local) on 127.0.0.1:6390 only
#
#   target  container       network                 published         password
#   test    be-cache-test   workflow-observability  none              BE_CACHE_PASSWORD, else BE_CACHE_PASSWORD_TEST,
#                                                                     else KeePassXC workflow-engine/BE_CACHE_PASSWORD_TEST
#   prod    be-cache-prod   workflow-engine-prod    none              BE_CACHE_PASSWORD, else KeePassXC
#                                                                     workflow-engine/BE_CACHE_PASSWORD_PROD (at a terminal)
#   local   be-cache-local  be-cache-local          127.0.0.1:6390    BE_CACHE_PASSWORD, else KeePassXC
#                                                                     workflow-engine/BE_CACHE_PASSWORD_LOCAL
#
# Same conventions as run_valkey.sh: the pinned image, the password passed by name in the environment
# (REDISCLI_AUTH) and written into valkey-server's config on stdin (never on a command line), no-new-
# privileges, the valkey user, a PING health check, idempotent (a healthy instance is left alone; nothing
# is ever removed). What differs, because everything in it is disposable:
#
#   no persistence     save "" and appendonly no, and no volume: a restart starts empty, which the app
#                      treats as misses (the invalidation tokens live in Postgres, not here)
#   maxmemory          BE_CACHE_MAXMEMORY, default 64mb, with allkeys-lru eviction: an evicted value
#                      is a miss, never a stale hit
#   maxclients         256 (each app worker's pool holds at most 8)
#   --memory           container limit BE_CACHE_CONTAINER_MEMORY, default 128m (maxmemory + overhead)
#
# Exit codes: 0 up; 1 failed; 2 usage.
set -euo pipefail

TARGET="${1:-test}"
IMAGE=valkey/valkey:9.1.3 # the image run_valkey.sh pins; tests/test_run_be_cache.py keeps the two equal
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PUBLISH=()
case "$TARGET" in
test)
    CONTAINER=be-cache-test
    NETWORK=workflow-observability
    ;;
prod)
    CONTAINER=be-cache-prod
    NETWORK=workflow-engine-prod
    ;;
local)
    CONTAINER=be-cache-local
    NETWORK=be-cache-local
    PUBLISH=(-p "127.0.0.1:${BE_CACHE_LOCAL_PORT:-6390}:6379")
    ;;
*)
    echo "Usage: scripts/run_be_cache.sh [test|prod|local]" >&2
    exit 2
    ;;
esac
CONTAINER="${BE_CACHE_CONTAINER:-$CONTAINER}"
NETWORK="${BE_CACHE_NETWORK:-$NETWORK}"
MAXMEMORY="${BE_CACHE_MAXMEMORY:-64mb}"
CONTAINER_MEMORY="${BE_CACHE_CONTAINER_MEMORY:-128m}"

# shellcheck source=scripts/deploy_common.sh
source "$repo_root/scripts/deploy_common.sh"
resolve_be_cache_password "$TARGET"
[ -n "${BE_CACHE_PASSWORD:-}" ] || {
    echo "No BE_CACHE_PASSWORD for $TARGET: set it, or add the KeePassXC entry (docs/be-cache.md)." >&2
    exit 1
}
case "$BE_CACHE_PASSWORD" in
*[!A-Za-z0-9_.~-]*)
    echo "BE_CACHE_PASSWORD may only contain letters, digits and . _ ~ - (it goes into a config line)." >&2
    exit 1
    ;;
esac
case "$MAXMEMORY" in
*[!0-9a-zA-Z]*)
    echo "BE_CACHE_MAXMEMORY must look like 64mb." >&2
    exit 1
    ;;
esac
export REDISCLI_AUTH="$BE_CACHE_PASSWORD"

ping_reply() {
    docker exec -e REDISCLI_AUTH "$CONTAINER" valkey-cli --no-auth-warning ping 2>/dev/null || true
}

wait_ready() {
    local reply=""
    for _ in $(seq 1 "${BE_CACHE_HEALTH_ATTEMPTS:-30}"); do
        reply="$(ping_reply)"
        case "$reply" in
        PONG) return 0 ;;
        *WRONGPASS* | *NOAUTH* | *"AUTH failed"*)
            echo "$CONTAINER is running with a different password than BE_CACHE_PASSWORD. It was left as it is." >&2
            echo "Its contents are disposable: see 'Rotating the password' in docs/be-cache.md." >&2
            return 1
            ;;
        esac
        sleep "${BE_CACHE_HEALTH_INTERVAL:-1}"
    done
    echo "$CONTAINER did not answer PING. Last log lines:" >&2
    docker logs --tail 20 "$CONTAINER" >&2 || true
    return 1
}

docker network inspect "$NETWORK" >/dev/null 2>&1 || docker network create "$NETWORK" >/dev/null

if docker container inspect "$CONTAINER" >/dev/null 2>&1; then
    if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" = true ]; then
        wait_ready
        echo "$CONTAINER is already up (network $NETWORK)."
        exit 0
    fi
    docker start "$CONTAINER" >/dev/null
    wait_ready
    echo "Started $CONTAINER (network $NETWORK)."
    exit 0
fi

export BE_CACHE_MAXMEMORY_CONF="$MAXMEMORY"
docker run -d --name "$CONTAINER" --restart unless-stopped \
    --network "$NETWORK" \
    "${PUBLISH[@]}" \
    --user valkey \
    --memory "$CONTAINER_MEMORY" \
    --security-opt no-new-privileges:true \
    -e REDISCLI_AUTH -e BE_CACHE_MAXMEMORY_CONF \
    --health-cmd 'valkey-cli --no-auth-warning ping | grep -q PONG' \
    --health-interval 10s --health-timeout 3s --health-retries 3 \
    "$IMAGE" \
    sh -c 'printf "requirepass %s\nsave \"\"\nappendonly no\nmaxmemory %s\nmaxmemory-policy allkeys-lru\nmaxclients 256\n" "$REDISCLI_AUTH" "$BE_CACHE_MAXMEMORY_CONF" | exec valkey-server -' >/dev/null
wait_ready
echo "Created $CONTAINER from $IMAGE (network $NETWORK, maxmemory $MAXMEMORY allkeys-lru, no persistence)."
