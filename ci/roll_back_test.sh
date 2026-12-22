#!/bin/bash
# Put the last known-good app back on test, but only if test is still running this commit's app.
#
#   ci/roll_back_test.sh <registry image> <short sha>
#
# Retrying a job in an old pipeline must not roll back whatever was deployed since. Only the app image is compared:
# it is the only one a rollback replaces.
set -euo pipefail

built="$(docker image inspect -f '{{.Id}}' "$1/app:test-$2" || true)"
running="$(docker inspect -f '{{.Image}}' workflow-engine-test || true)"
if [ -n "$running" ] && [ "$built" != "$running" ]; then
    echo "Not rolling back: test runs $running, not this commit's app (${built:-its image is gone})."
    echo "Either it was already rolled back, or something newer is deployed. Check test before doing it by hand."
    exit 0
fi
echo "cd_e2e failed -- rolling back to last known-good :test-stable"
./scripts/deploy_test_simple.sh "$1/app:test-stable"
