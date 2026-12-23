#!/usr/bin/env bash
# The socket_security CI job (docs/supply-chain-security.md). Two scans:
#   1. this repository's locked packages;
#   2. a throwaway project that pins two releases Socket is known to call malware, to show that the scan
#      still catches something. Only the list of names is sent. Nothing on it is ever installed.
#
# Exit codes: 0 clean; 1 Socket blocks a package this repo locks (stops the deploy); 3 the scan could not
# run, or missed the known-bad packages (a warning: it says nothing about our packages, and Socket being
# down must not stop a deploy).
set -uo pipefail

# Pinned: this runs with an API token, and older versions exited 1 for their own errors, which would
# read as malware here.
SOCKET_CLI_VERSION=2.16.10
KNOWN_BAD=("lightning==2.6.2" "telnyx==4.87.1") # socket.dev/blog: lightning-pypi-package-compromised, telnyx-python-sdk-compromised
REPORT=.agents/reports/security/socket.json

warn() { echo "WARNING: $1" >&2; exit 3; }

pip install --quiet "socketsecurity==$SOCKET_CLI_VERSION" || warn "the Socket scanner could not be installed."
mkdir -p "$(dirname "$REPORT")"

# --strict-blocking and --ignore-commit-files: judge everything that is locked, on every run. By default
# Socket judges only what this commit added, so the next merge would deploy a package this one blocked.
echo "== This repository's packages"
socketcli --integration gitlab --repo "$CI_PROJECT_NAME" --branch "$CI_COMMIT_REF_NAME" \
    --commit-sha "$CI_COMMIT_SHA" --ignore-commit-files --strict-blocking \
    --enable-json --json-file "$REPORT"
case $? in
    0) ;;
    1) echo "Socket blocks a package in uv.lock: see the alerts above and $REPORT. Not deploying." >&2; exit 1 ;;
    *) warn "the Socket scan did not finish, so the packages were not checked." ;;
esac

echo "== Known-bad packages, which the scan must block"
check="$(mktemp -d)"
trap 'rm -rf "$check"' EXIT
printf '%s\n' "${KNOWN_BAD[@]}" > "$check/requirements.txt"
(cd "$check" && socketcli --repo socket-self-check --branch main --enable-diff --strict-blocking)
case $? in
    1) echo "Blocked, as it should be." ;;
    0) warn "Socket let known malware through (${KNOWN_BAD[*]}). Check the security policy on socket.dev." ;;
    *) warn "the check on known-bad packages did not finish." ;;
esac
