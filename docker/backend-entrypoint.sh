#!/bin/sh
set -eu
umask 077
# The database health check ensures the private shared secret already exists.
password=$(cat /run/accops/db-secret/postgres-password)
export GAM_DATABASE_URL="postgresql://accops:$password@postgres:5432/accops"
Xvfb "$DISPLAY" -screen 0 1600x1200x24 -nolisten tcp &
exec "$@"
