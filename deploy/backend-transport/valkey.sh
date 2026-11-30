#!/bin/sh
set -eu
test -n "$REDISCLI_AUTH"
# Valkey's ACL accepts a SHA-256 password verifier. This avoids putting the
# plaintext in argv or interpreting special characters as Valkey config syntax.
hash=$(printf '%s' "$REDISCLI_AUTH" | sha256sum)
hash=${hash%% *}
if [ -n "${BE_CACHE_LISTENER:-}" ]; then
    chown valkey:20000 /run/be-cache
    chmod 2750 /run/be-cache
fi
cache_config=
if [ -n "${BE_CACHE_LISTENER:-}" ]; then
    cache_config='unixsocket /run/be-cache/valkey.sock
unixsocketperm 770
save ""
appendonly no
maxmemory 64mb
maxmemory-policy allkeys-lru
maxclients 256'
fi
exec docker-entrypoint.sh valkey-server - <<EOF_CONFIG
dir /data
user default on #$hash ~* &* +@all
$cache_config
EOF_CONFIG
