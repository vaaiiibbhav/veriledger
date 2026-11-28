# VeriLedger

Financial risk, reconciliation and audit platform. Synthetic data only.

VeriLedger is built as a correct ledger first and an AI investigator second. The financial core enforces its invariants in PostgreSQL and is tested without any LLM in the process. See [ADR-0001](docs/adr/0001-postgres-truth-no-llm-in-core.md).

**Status: M1 (ledger core).** A double-entry ledger and its posting service, usable as a Python library. There is no ledger HTTP API, authentication or audit log yet.

## What the database guarantees

These hold for any SQL the application role sends, not only through the service:

| Guarantee | Enforced by |
|---|---|
| An entry has at least two lines, and debits equal credits in each currency | deferred constraint triggers |
| Lines can only be added by the transaction that created the entry, even after a database restore | the same check |
| A protected account never goes negative, including under concurrent spending | the same check, after locking the accounts |
| A line uses its account's currency | composite foreign key |
| A reversal mirrors an entry of an earlier transaction exactly, once, and never reverses a reversal | the check and a unique key |
| Entries, lines and idempotency claims are never updated, deleted or truncated | privileges and triggers |
| Ids, timestamps and transaction ids are set by the server, never by the application | column-level grants |

The posting service adds idempotency: a retried request returns the original result, and a different request under the same key is refused. How this works, and what it does **not** protect against, is in [ADR-0003](docs/adr/0003-ledger-enforcement.md).

Each database protection has a test that removes it and shows the bad write succeeding. The one exception is the order in which the check locks accounts, which no test can force (see the ADR).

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

## Using the ledger

```python
from veriledger.config import load_settings
from veriledger.db import make_engine
from veriledger.ledger import service
from veriledger.ledger.models import AccountType
from veriledger.ledger.money import Money
from veriledger.ledger.service import credit, debit

engine = make_engine(load_settings().database_url)
cash = service.open_account(
    engine, code="cash", name="Cash", account_type=AccountType.ASSET, currency="INR"
)
wallet = service.open_account(
    engine, code="wallet-1", name="Wallet", account_type=AccountType.LIABILITY, currency="INR"
)
amount = Money(50_000, "INR")  # minor units: 500.00
service.post_entry(
    engine,
    client_id="demo",
    idempotency_key="deposit-1",
    actor="demo",
    description="deposit",
    lines=[debit(cash, amount), credit(wallet, amount)],
)
print(service.balance(engine, wallet))
```

Corrections use `service.reverse_entry`; history is never edited.

## Checks (all run in CI)

```
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run --env-file .env alembic check
uv run --env-file .env pytest
```

CI also sets `VERILEDGER_PROPERTY_PROFILE=ci`, which gives the property suite its full budget.

Tests rebuild the `veriledger_test` database from nothing on every run. Downgrading any other database refuses to drop tables that hold rows unless you pass `-x allow_data_loss=true`.

## Database roles

| Role | Used by | Can |
|---|---|---|
| `veriledger_admin` | Alembic, init script | everything (superuser) |
| `veriledger_app` | API and workers | only what each migration grants: reads, and inserts into the ledger tables. Not a superuser, owns nothing, cannot run DDL or disable triggers |

The init script in `docker/postgres/initdb/` runs only when the data volume is empty. `docker compose down -v` resets it, deleting all local data.

## Layout

```
src/veriledger/          config.py, db.py, app.py
src/veriledger/ledger/   money, errors, models, posting service
migrations/              Alembic environment and revisions
tests/unit/              no database needed
tests/integration/       database rules, privileges, migrations, service
tests/concurrency/       lock races and storms
tests/property/          stateful property suite
docs/adr/                architecture decisions
```
