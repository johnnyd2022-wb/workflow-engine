#!/bin/bash
# Fail unless the test site is running the images built for this commit.
#
#   ci/assert_on_test.sh <registry image> <short sha>
#
# cd_e2e and promote_test_stable ask this. Without it a retried cd_e2e could pass against the older app that
# rollback_test_on_failure put back, or a retried build could replace test-<sha> with an image that was never
# deployed, and an image that failed on test would still get its production tag.
set -euo pipefail

for pair in app:workflow-engine-test mcp:workflow-engine-mcp-test; do
    built="$(docker image inspect -f '{{.Id}}' "$1/${pair%%:*}:test-$2")"
    running="$(docker inspect -f '{{.Image}}' "${pair#*:}")"
    if [ -z "$built" ] || [ "$built" != "$running" ]; then
        echo "❌ ${pair#*:} runs $running, not this commit's ${pair%%:*} image $built." >&2
        echo "Retry deploy_test first, or merge a fix." >&2
        echo "If you retry and cd_e2e fails again, retry rollback_test_on_failure by hand: once it has succeeded," >&2
        echo "GitLab does not run it again, and test stays on the failing app." >&2
        exit 1
    fi
done
echo "The test site runs this commit's images."
