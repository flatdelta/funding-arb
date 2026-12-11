#!/usr/bin/env bash
# Restore the bot's Postgres state from a backup produced by the
# postgres-backup compose service.
#
# Usage:
#   bash scripts/restore_postgres.sh daily/funding_bot-20260508-000000.sql.gz

set -euo pipefail

readonly FILE="${1:-}"
if [[ -z "$FILE" ]]; then
    echo "Usage: $0 <backup-file>"
    echo "       e.g. daily/funding_bot-20260508-000000.sql.gz"
    exit 2
fi

readonly COMPOSE="docker compose -f deployment/docker-compose.yml"
readonly ENV_FILE="${BOT_ENV_FILE:-.env}"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "ERROR: $ENV_FILE not found. Set BOT_ENV_FILE or run from repo root."
    exit 1
fi

# Source env without inheriting all of compose's eyebrow-raising magic
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

: "${POSTGRES_USER:?POSTGRES_USER must be set in $ENV_FILE}"
: "${POSTGRES_DB:?POSTGRES_DB must be set in $ENV_FILE}"

cat <<EOF
This will:
  * stop bot + funding-api containers
  * DROP DATABASE $POSTGRES_DB (irreversible - make a fresh dump first if unsure)
  * restore schema + data from /backups/$FILE
  * restart bot + funding-api

Continue? [y/N]
EOF
read -r reply
if [[ "$reply" != "y" && "$reply" != "Y" ]]; then
    echo "aborted."
    exit 0
fi

echo "-> stopping consumers"
$COMPOSE stop bot funding-api 2>/dev/null || true

echo "-> verifying backup exists"
$COMPOSE exec postgres-backup test -f "/backups/$FILE" || {
    echo "ERROR: /backups/$FILE not found in postgres-backup container"
    exit 1
}

echo "-> recreating database $POSTGRES_DB"
$COMPOSE exec postgres psql -U "$POSTGRES_USER" -d postgres -c \
    "DROP DATABASE IF EXISTS \"$POSTGRES_DB\" WITH (FORCE);"
$COMPOSE exec postgres psql -U "$POSTGRES_USER" -d postgres -c \
    "CREATE DATABASE \"$POSTGRES_DB\" OWNER \"$POSTGRES_USER\";"

echo "-> piping $FILE through psql"
$COMPOSE exec postgres-backup sh -c "gunzip -c /backups/$FILE" | \
    $COMPOSE exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"

echo "-> resetting SERIAL sequences"
$COMPOSE exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<'SQL'
DO $$
DECLARE
    r RECORD;
    seq TEXT;
BEGIN
    FOR r IN
        SELECT n.nspname AS schema, c.relname AS table, a.attname AS column
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE c.relkind = 'r'
          AND n.nspname = 'public'
          AND a.attnum > 0
          AND NOT a.attisdropped
          AND pg_get_serial_sequence(format('%I.%I', n.nspname, c.relname), a.attname) IS NOT NULL
    LOOP
        seq := pg_get_serial_sequence(format('%I.%I', r.schema, r.table), r.column);
        EXECUTE format(
            'SELECT setval(%L, COALESCE((SELECT MAX(%I) FROM %I.%I), 0) + 1, false)',
            seq, r.column, r.schema, r.table
        );
    END LOOP;
END $$;
SQL

echo "-> restarting consumers"
$COMPOSE start bot funding-api 2>/dev/null || true

echo "✓ restore complete."
