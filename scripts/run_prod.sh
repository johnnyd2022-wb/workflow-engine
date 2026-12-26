#!/usr/bin/env bash
# (Re)start production on this machine, with the image that was tested on test.
#
#   scripts/run_prod.sh            fetch the tested image, back up, migrate, restart
#   PROD_HOST_PORT=8010 scripts/run_prod.sh
#
# What it does, in order, stopping at the first failure:
#   0. requires clean tracked files at freshly fetched origin/main, takes a deploy lock, and requires that
#      main's pipeline for that commit has passed, full test suite included (scripts/check_main_tested.py)
#   1. loads production secrets from KeePassXC (scripts/prod_secrets.py); never from a file
#   2. takes the app and MCP images CI built from that commit and promoted after they passed on test. Nothing is
#      built here (released_image in scripts/deploy_common.sh)
#   3. makes sure the database container is up (scripts/prod_db.sh), and the shared rate-limit store
#      (scripts/run_valkey.sh prod: valkey-prod, design review S4)
#   4. backs the database up (including on first deploy) -- a failed backup stops the deploy
#   5. runs migrations with the new image
#   6. checks a candidate alongside the old app, then hands over the port with rollback
#   7. once the app is healthy, starts the Xero sync worker (xero-sync-prod; optional, never fails the deploy)
#      and then the public MCP server from the same commit
#      (scripts/run_mcp.sh prod). Its failure fails this script but never rolls the app back.
#
# The app listens on 127.0.0.1:${PROD_HOST_PORT} only; whatever fronts production (the
# Cloudflare tunnel) connects to it there. Uploaded files live on named volumes, so a
# redeploy keeps them.
set -euo pipefail

CONTAINER=workflow-engine-prod
NETWORK=workflow-engine-prod
HOST_PORT="${PROD_HOST_PORT:-8010}"

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

# shellcheck source=scripts/deploy_common.sh
source "$repo_root/scripts/deploy_common.sh"
DEPLOY_ENV=prod
DEPLOY_NAME=Production
APP_PORT=8000
PUBLISH_ADDRESS="127.0.0.1:${HOST_PORT}:8000"
REGISTRY_IMAGE=registry.gitlab.com/whistlebird/workflow-engine
acquire_deploy_lock

echo "== Checkout"
check_checkout
source_sha="$(git rev-parse HEAD)"
# main deploys to test before its full suite has run, so its newest commit may not be fully tested yet.
python3 scripts/check_main_tested.py "$source_sha"
release="$(git rev-parse --short=12 HEAD)-$(date +%s)-$$"
CANDIDATE="$CONTAINER-candidate-$release"
PREVIOUS="$CONTAINER-previous-$release"

echo "== Secrets"
# Keep the export's exit status: eval "$(...)" would hide a KeePass failure.
secret_exports="$(python3 scripts/prod_secrets.py export)"
eval "$secret_exports"
unset secret_exports
for name in POSTGRES_PASSWORD FLASK_SECRET_KEY BACKUP_CODE_ENCRYPTION_KEY XERO_TOKEN_ENCRYPTION_KEY \
    GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET VALKEY_PASSWORD; do
    [ -n "${!name:-}" ] || { echo "Missing $name." >&2; exit 1; }
    export "${name?}"
done
export XERO_CLIENT_ID="${XERO_CLIENT_ID:-}" XERO_CLIENT_SECRET="${XERO_CLIENT_SECRET:-}"
[ -n "$XERO_CLIENT_ID" ] || echo "Note: no Xero credentials; Sales cannot connect to Xero until they are added."

SECRET_ENV=(-e ENVIRONMENT=prod -e POSTGRES_PASSWORD -e FLASK_SECRET_KEY -e BACKUP_CODE_ENCRYPTION_KEY
    -e XERO_TOKEN_ENCRYPTION_KEY -e XERO_CLIENT_ID -e XERO_CLIENT_SECRET
    -e GOOGLE_CLIENT_ID -e GOOGLE_CLIENT_SECRET)

echo "== Images"
IMAGE="$(released_image app "$source_sha")"
MCP_IMAGE="$(released_image mcp "$source_sha")"
echo "App $IMAGE, MCP server $MCP_IMAGE"
# Catch edits or a newer main arriving since the first check before touching the database.
check_checkout "$source_sha"

echo "== Database"
scripts/prod_db.sh up

# The shared rate-limit store (design review S4), on the same network, before the app needs it.
echo "== Valkey"
bash scripts/run_valkey.sh prod
# be-cache (docs/be-cache.md): only if its password exists. prod.ini ships [cache] enabled = false, so
# even a running be-cache-prod is unused until the founder turns it on. Never fails the deploy.
resolve_be_cache_password prod
BE_CACHE_ARGS=()
if [ -n "$BE_CACHE_PASSWORD" ]; then
    echo "== be-cache"
    if bash scripts/run_be_cache.sh prod; then
        BE_CACHE_ARGS=(-e BE_CACHE_PASSWORD)
    else
        echo "Note: be-cache-prod did not start; the app runs uncached." >&2
    fi
fi
backup_file="$(scripts/prod_db.sh backup)"
echo "Backup: $backup_file"

echo "== Migrations"
docker run --rm --network "$NETWORK" "${SECRET_ENV[@]}" "$IMAGE" uv run alembic upgrade head

echo "== App"
docker volume create workflow-engine-prod-evidence >/dev/null
docker volume create workflow-engine-prod-process-docs >/dev/null

APP_ARGS=("${SECRET_ENV[@]}" -e VALKEY_PASSWORD "${BE_CACHE_ARGS[@]}"
    -v workflow-engine-prod-evidence:/data/evidence
    -v workflow-engine-prod-process-docs:/data/process_docs
)
deploy_app -e XERO_WEBHOOK_KEY

# The standalone Xero sync worker (spec .agents/specs/xero_sync.md): same image and environment, its own container.
# Optional, as be-cache is: a failed start never fails the deploy or rolls the app back. prod.ini ships
# [xero_sync] enabled = false, so the worker only beats its heartbeat until the founder turns it on.
echo "== Xero sync worker"
# Only the cleanup worker needs access to staff uploads.
APP_ARGS+=(-e ADMIN_DOCUMENTS_ROOT=/data/admin_documents -v workflow-engine-admin-documents:/data/admin_documents)
start_xero_sync_worker || echo "Note: xero-sync-prod did not start; run the deploy again, or see scripts/deploy_common.sh." >&2

# The public MCP server (bize_mcp, roadmap 8.2d) goes in once the app is healthy, from the same
# commit. deploy_app has committed by now, so nothing below can roll the app back: an MCP failure
# only fails this script's final status. Its one secret is VALKEY_PASSWORD, for its rate-limit windows.
echo "== MCP server"
mcp_status=0
MCP_IMAGE="$MCP_IMAGE" bash "$repo_root/scripts/run_mcp.sh" prod || mcp_status=$?
if [ "$mcp_status" -ne 0 ]; then
    echo "The app is up and was left as deployed, but the MCP server is not (exit $mcp_status)." >&2
    echo "Fix the cause and run: MCP_IMAGE=$MCP_IMAGE scripts/run_mcp.sh prod (it reads VALKEY_PASSWORD from KeePassXC)" >&2
    exit "$mcp_status"
fi
