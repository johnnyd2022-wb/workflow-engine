#!/bin/sh
set -eu
chown postgres:20000 /run/be-postgres
chmod 2750 /run/be-postgres
exec docker-entrypoint.sh postgres \
    -c hba_file=/etc/be-pg-hba.conf \
    -c unix_socket_directories=/var/run/postgresql,/run/be-postgres \
    -c unix_socket_permissions=0770 \
    -c password_encryption=scram-sha-256 \
    -c max_connections=200
