#!/bin/sh
set -eu

postgres_password=$(cat /run/secrets/postgres_password)
app_db_password=$(cat /run/secrets/app_db_password)
: "${postgres_password:?Файл postgres_password пуст}"
: "${app_db_password:?Файл app_db_password пуст}"

PGPASSWORD="$postgres_password" APP_DB_PASSWORD="$app_db_password" \
    exec psql --host=db --username=postgres --dbname=rustapp_addon \
    --no-password --no-psqlrc --set=ON_ERROR_STOP=1 <<'SQL'
\getenv app_db_password APP_DB_PASSWORD
BEGIN;
SELECT pg_advisory_xact_lock(hashtext('rustapp-addon:db-setup'));
SELECT format('CREATE ROLE rustapp_app LOGIN PASSWORD %L', :'app_db_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rustapp_app')
\gexec
ALTER DATABASE rustapp_addon OWNER TO rustapp_app;
COMMIT;
SQL
