#!/usr/bin/env bash
# Human-triggered staging deploy from clean tracked files at current main. Build, back up, migrate,
# check a candidate alongside the running app, then hand over with app rollback.
# TEST_HOST_PORT defaults to 8001. The registry CD path is deploy_test_simple.sh.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
# shellcheck source=scripts/deploy_common.sh
source "$repo_root/scripts/deploy_common.sh"
DEPLOY_ENV="test"
DEPLOY_NAME=Staging
CONTAINER=workflow-engine-test
NETWORK=workflow-observability
HOST_PORT="${TEST_HOST_PORT:-8001}"
APP_PORT=8001
PUBLISH_ADDRESS="127.0.0.1:${HOST_PORT}:8001"
acquire_deploy_lock

echo "== Checkout"
check_checkout
source_sha="$(git rev-parse HEAD)"
release="$(git rev-parse --short=12 HEAD)-$(date +%s)-$$"
IMAGE="workflow-engine:test-$release"
CANDIDATE="$CONTAINER-candidate-$release"
PREVIOUS="$CONTAINER-previous-$release"

export ENVIRONMENT=test
echo "== Secrets"
if [ -z "${FLASK_SECRET_KEY:-}" ]; then
    FLASK_SECRET_KEY="$(uv run python -c 'from scripts.local_secrets import get_keepass_entry; print(get_keepass_entry(entry_name="workflow-engine/FLASK_SECRET_KEY_TEST").get("Password", "").strip())')"
fi
if [ "${#FLASK_SECRET_KEY}" -lt 32 ] || [ "$(printf '%s' "$FLASK_SECRET_KEY" | sha256sum | cut -c1-64)" = 78a6c76148cb9a58742db50123c5c63dde01cdcadb51683eaad0dc44ae9569b9 ]; then
    echo "A strong FLASK_SECRET_KEY is required before starting test." >&2
    exit 1
fi
if [ -z "${GOOGLE_CLIENT_ID:-}" ]; then
    GOOGLE_CLIENT_ID="$(uv run python -c 'from scripts.local_secrets import get_keepass_entry; print(get_keepass_entry(entry_name="workflow-engine/GOOGLE_CLIENT_ID").get("Password", "").strip())')"
fi
if [ -z "${GOOGLE_CLIENT_SECRET:-}" ]; then
    GOOGLE_CLIENT_SECRET="$(uv run python -c 'from scripts.local_secrets import get_keepass_entry; print(get_keepass_entry(entry_name="workflow-engine/GOOGLE_CLIENT_SECRET").get("Password", "").strip())')"
fi
# Prefer the test-specific password over a generic host environment value.
POSTGRES_PASSWORD="${POSTGRES_PASSWORD_TEST:-${POSTGRES_PASSWORD:-}}"
if [ -z "$POSTGRES_PASSWORD" ]; then
    POSTGRES_PASSWORD="$(uv run python -c 'from app.utils.config_loader import config; print(config.db_password)')"
fi
for name in POSTGRES_PASSWORD GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET; do
    [ -n "${!name:-}" ] || { echo "Missing $name." >&2; exit 1; }
done
export FLASK_SECRET_KEY GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET POSTGRES_PASSWORD
export XERO_CLIENT_ID_TEST="${XERO_CLIENT_ID_TEST:-}" XERO_CLIENT_SECRET_TEST="${XERO_CLIENT_SECRET_TEST:-}"
export xero_client_id_test="${xero_client_id_test:-}" xero_client_secret_test="${xero_client_secret_test:-}"
# Telemetry is optional, as in the registry CD path. Resolve before starting Docker.
POSTHOG_PROJECT_API_KEY="${POSTHOG_PROJECT_API_KEY:-}"
if [ -z "$POSTHOG_PROJECT_API_KEY" ]; then
    POSTHOG_PROJECT_API_KEY="$(uv run python -c 'from app.utils.config_loader import config; print(config.rum_posthog_api_key)' 2>/dev/null || true)"
fi
export POSTHOG_PROJECT_API_KEY
APP_ARGS=(--add-host host.docker.internal:host-gateway
    # Files people upload. Without these they live in the container, and every deploy deletes them.
    -v workflow-engine-test-evidence:/app/app/core/evidence_storage
    -v workflow-engine-test-process-docs:/app/app/core/process_docs_storage
    # Lets an admin give someone a role limited to some sites. The test site only; production ignores it.
    -e SELECTED_SITE_ROLES=on
    -e ENVIRONMENT=test -e FLASK_SECRET_KEY -e GOOGLE_CLIENT_ID -e GOOGLE_CLIENT_SECRET
    -e POSTHOG_PROJECT_API_KEY -e POSTGRES_PASSWORD
    -e XERO_CLIENT_ID_TEST -e XERO_CLIENT_SECRET_TEST -e xero_client_id_test -e xero_client_secret_test)
# The keys that seal Xero tokens and 2FA backup codes, from KeePassXC (or the environment).
resolve_encryption_keys test || exit 1
APP_ARGS+=("${ENCRYPTION_KEY_ARGS[@]}")

echo "== Build"
build_image_from_head app "$IMAGE" "$source_sha"
check_checkout "$source_sha"

echo "== Database backup"
backup_file="$(backup_database workflow-engine-test-db workflow_rw workflow-engine-test \
    "${TEST_DB_BACKUP_DIR:-$HOME/db-backups/workflow-engine-test}" workflow-engine-test)"
echo "Backup: $backup_file"
# The shared development/test database must already be running. Never recreate,
# downgrade, restore, or change its schema to a branch's head as deployment recovery.
docker network inspect "$NETWORK" >/dev/null 2>&1 || docker network create "$NETWORK" >/dev/null
# The shared rate-limit store (design review S4), as in deploy_test_simple.sh: optional for test.
resolve_valkey_password test
if [ -n "$VALKEY_PASSWORD" ]; then
    echo "== Valkey"
    bash scripts/run_valkey.sh test
    APP_ARGS+=(-e VALKEY_PASSWORD)
else
    echo "Note: no VALKEY_PASSWORD; rate limits stay per worker and MCP cannot be switched on."
fi
# be-cache (docs/be-cache.md): a separate Valkey for disposable cached values. Optional: without its
# password the app computes every read, exactly as before.
resolve_be_cache_password test
if [ -n "$BE_CACHE_PASSWORD" ]; then
    echo "== be-cache"
    if bash scripts/run_be_cache.sh test; then
        APP_ARGS+=(-e BE_CACHE_PASSWORD)
    else
        echo "Note: be-cache-test did not start; the app runs uncached." >&2
    fi
else
    echo "Note: no BE_CACHE_PASSWORD; be-cache is not started and every cached read computes."
fi
echo "== Migrations"
docker run --rm --network "$NETWORK" "${APP_ARGS[@]}" "$IMAGE" uv run alembic upgrade head

deploy_app -e XERO_WEBHOOK_KEY_TEST

# The standalone Xero sync worker (spec .agents/specs/xero_sync.md): same image, its own container. Optional, as
# be-cache is: a failed start never fails the deploy, and the app only queues syncs, so nothing is lost meanwhile.
echo "== Xero sync worker"
start_xero_sync_worker || echo "Note: xero-sync-test did not start; queued Xero syncs wait until it does." >&2
