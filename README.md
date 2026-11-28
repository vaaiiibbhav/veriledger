# VeriLedger

Financial risk, reconciliation and audit platform. Synthetic data only.

VeriLedger is built as a correct ledger first and an AI investigator second. The financial core enforces its invariants in PostgreSQL and is tested without any LLM in the process. See [ADR-0001](docs/adr/0001-postgres-truth-no-llm-in-core.md).

**Status: M0 (scaffold).** The repository, toolchain, local stack, migrations baseline, health and readiness endpoints, and CI are in place. No ledger functionality exists yet.

## Prerequisites

- [uv](https://docs.astral.sh/uv/). It installs the pinned Python (3.13) itself.
- Docker with Compose v2.

## Quickstart

Copy `.env.example` to `.env` and replace every `change-me-*` password, using the same values inside the two URLs. Then, one command per line (these also work in Windows PowerShell 5.1):

```
docker compose up -d --wait
uv sync --locked
uv run --env-file .env alembic upgrade head
uv run --env-file .env pytest
uv run --env-file .env uvicorn veriledger.app:create_app --factory --host 127.0.0.1 --port 8000
```

- `GET /health`: liveness. `200 {"status":"ok"}` whenever the process is up.
- `GET /ready`: readiness. `200` when Postgres answers as the app role, otherwise `503 {"status":"unavailable"}` within about 2 seconds.

## Checks (all run in CI)

```
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run --env-file .env alembic check
uv run --env-file .env pytest
```

## Database roles

| Role | Used by | Can |
|---|---|---|
| `veriledger_admin` | Alembic, init script | everything (superuser) |
| `veriledger_app` | API and workers | connect; later, only the grants each migration gives it. Not a superuser, owns nothing, cannot run DDL or disable triggers |

The init script in `docker/postgres/initdb/` runs only when the data volume is empty. `docker compose down -v` resets it, deleting all local data.

## Layout

```
src/veriledger/   config.py, db.py, app.py
migrations/       Alembic environment and revisions
tests/unit/       no database needed
tests/integration/ needs the compose stack; uses only the veriledger_test database
docs/adr/         architecture decisions
```
