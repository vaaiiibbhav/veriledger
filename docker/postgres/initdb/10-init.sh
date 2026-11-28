#!/usr/bin/env bash
# Runs once, when the data volume is empty (docker-entrypoint-initdb.d).
# Creates the non-superuser runtime role and the test database.
# Schema objects are created by Alembic as veriledger_admin, never by the app role.
set -euo pipefail

# The password is passed as a psql variable (:'app_pw'), so psql quotes it;
# the quoted heredoc stops the shell from expanding anything inside the SQL.
psql -v ON_ERROR_STOP=1 -v app_pw="$VERILEDGER_APP_DB_PASSWORD" \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE veriledger_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD :'app_pw';
CREATE DATABASE veriledger_test;
REVOKE ALL ON DATABASE veriledger, veriledger_test FROM PUBLIC;
GRANT CONNECT ON DATABASE veriledger, veriledger_test TO veriledger_app;
SQL
