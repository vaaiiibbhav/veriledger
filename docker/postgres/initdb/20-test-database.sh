#!/usr/bin/env bash
# Development and CI only: compose.prod.yaml does not mount this script.
# Creates the database the integration tests use (tests/conftest.py).
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE DATABASE veriledger_test;
REVOKE ALL ON DATABASE veriledger_test FROM PUBLIC;
GRANT CONNECT ON DATABASE veriledger_test TO veriledger_app;
SQL
