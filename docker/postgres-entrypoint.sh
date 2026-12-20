#!/bin/sh
set -eu
# Keep the app password separate from the PostgreSQL superuser. The API can
# only read the app password, even when the named volumes outlive containers.
secrets=/run/accops/db-secret
file=$secrets/postgres-password
chown postgres:10001 "$secrets"
chmod 750 "$secrets"
if [ ! -s "$file" ]; then
    if [ -f "$PGDATA/PG_VERSION" ]; then
        echo 'Missing db-secret volume for existing database. Restore it from backup.' >&2
        exit 1
    fi
    od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]' > "$file.tmp"
    [ "$(wc -c < "$file.tmp")" -eq 64 ]
    chown postgres:10001 "$file.tmp"
    chmod 440 "$file.tmp"
    mv "$file.tmp" "$file"
fi
# The admin role is accessed locally over the Unix socket for DB maintenance.
export POSTGRES_PASSWORD="$(od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]')"
exec /usr/local/bin/docker-entrypoint.sh "$@"
