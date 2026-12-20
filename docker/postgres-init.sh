#!/bin/sh
set -eu
export ACCOPS_PASSWORD="$(cat /run/accops/db-secret/postgres-password)"
psql -v ON_ERROR_STOP=1 --single-transaction -f - --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv password ACCOPS_PASSWORD
CREATE ROLE accops LOGIN PASSWORD :'password';
ALTER DATABASE accops OWNER TO accops;
SQL
