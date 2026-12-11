-- obs_reader: the observability stack's only database identity. Bootstrap script,
-- idempotent; run against the postgres container:
--
--   docker exec -i deployment-postgres-1 psql -U funding_bot -d funding_bot_live \
--     -v obs_password="'<password>'" -f - < observability/postgres/create_obs_reader.sql
--   docker exec -i deployment-postgres-1 psql -U funding_bot -d funding_bot_dry_run \
--     -v obs_password="'<password>'" -f - < observability/postgres/create_obs_reader.sql

-- psql variables do not expand inside dollar-quoted blocks; the SELECT...\gexec
-- idiom interpolates OUTSIDE and executes the result.
SELECT format('CREATE ROLE obs_reader LOGIN PASSWORD %L', :'obs_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs_reader')
\gexec

ALTER ROLE obs_reader SET statement_timeout = '5s';

GRANT CONNECT ON DATABASE funding_bot_live TO obs_reader;
GRANT CONNECT ON DATABASE funding_bot_dry_run TO obs_reader;

-- Per-database grants: run this file against each database; the DO block below
-- grants on whatever contract views exist in the current one (v_obs_* exist
-- only in live, where the treasury runs).
DO $$
DECLARE
    v record;
BEGIN
    FOR v IN
        SELECT table_name FROM information_schema.views
        WHERE table_name LIKE 'v_api_%' OR table_name LIKE 'v_obs_%'
    LOOP
        EXECUTE format('GRANT SELECT ON %I TO obs_reader', v.table_name);
    END LOOP;
END
$$;
