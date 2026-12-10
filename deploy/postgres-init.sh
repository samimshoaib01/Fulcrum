#!/bin/sh
set -eu

psql --set ON_ERROR_STOP=1 <<'SQL'
\getenv app_password FULCRUM_DB_PASSWORD
\getenv migration_password FULCRUM_MIGRATION_PASSWORD
BEGIN;
SELECT pg_advisory_xact_lock(670857435);
SELECT 'CREATE ROLE fulcrum LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fulcrum')
\gexec
SELECT 'CREATE ROLE fulcrum_migrate LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fulcrum_migrate')
\gexec
ALTER ROLE fulcrum WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB PASSWORD :'app_password';
ALTER ROLE fulcrum_migrate WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB PASSWORD :'migration_password';
GRANT CONNECT ON DATABASE fulcrum TO fulcrum, fulcrum_migrate;
GRANT USAGE, CREATE ON SCHEMA public TO fulcrum_migrate;
GRANT USAGE ON SCHEMA public TO fulcrum;
REVOKE CREATE ON SCHEMA public FROM fulcrum, PUBLIC;

-- Transfer Fulcrum-owned objects from older Compose volumes that used a single role.
SELECT format('ALTER TABLE %I.%I OWNER TO fulcrum_migrate', n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
    AND pg_get_userbyid(c.relowner) = 'fulcrum'
    AND (c.relname ~ '^(fulcrum_|routing_|billing_)'
         OR c.relname IN ('benchmark_runs', 'model_performance_measurements'))
\gexec

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO fulcrum;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO fulcrum;
ALTER DEFAULT PRIVILEGES FOR ROLE fulcrum_migrate IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO fulcrum;
ALTER DEFAULT PRIVILEGES FOR ROLE fulcrum_migrate IN SCHEMA public GRANT USAGE ON SEQUENCES TO fulcrum;
COMMIT;
SQL
