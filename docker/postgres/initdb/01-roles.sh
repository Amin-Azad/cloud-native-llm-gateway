#!/usr/bin/env bash
# Local bootstrap for llm-gateway's PostgreSQL. Runs once, when the data volume is first
# initialised (docker-entrypoint-initdb.d), as the container's superuser.
#
# Creates: the migration and runtime roles (no elevated attributes), the databases
# llm_gateway and llm_gateway_test, and schema llm_gateway (owned by the migration role) in
# each. Grants on the schema itself are done by migrations, not here.
set -euo pipefail

: "${LLMGW_MIGRATOR_PASSWORD:?must be set}"
: "${LLMGW_APP_PASSWORD:?must be set}"

# Passwords are read inside psql with \getenv, so they never appear in a process argument list.
# log_min_error_statement=panic keeps a failing CREATE ROLE ... PASSWORD out of the server log.
psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname postgres <<'SQL'
SET log_min_error_statement = panic;
\getenv migrator_pw LLMGW_MIGRATOR_PASSWORD
\getenv app_pw LLMGW_APP_PASSWORD
CREATE ROLE llm_gateway_migrator
  LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  PASSWORD :'migrator_pw';
CREATE ROLE llm_gateway_app
  LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT
  PASSWORD :'app_pw';
SQL

for db in llm_gateway llm_gateway_test; do
  psql -v ON_ERROR_STOP=1 --no-psqlrc -v db="$db" --username "$POSTGRES_USER" --dbname postgres <<'SQL'
CREATE DATABASE :"db";
-- New databases grant CONNECT and TEMPORARY to PUBLIC by default; remove that.
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO llm_gateway_migrator, llm_gateway_app;
ALTER ROLE llm_gateway_migrator IN DATABASE :"db" SET search_path = llm_gateway;
ALTER ROLE llm_gateway_app IN DATABASE :"db" SET search_path = llm_gateway;
\connect :db
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA llm_gateway AUTHORIZATION llm_gateway_migrator;
SQL
done

echo "llm-gateway: roles, databases and schemas created"
