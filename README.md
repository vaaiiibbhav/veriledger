# VeriLedger

Financial risk, reconciliation and audit platform. Synthetic data only.

VeriLedger is built as a correct ledger first and an AI investigator second. The financial core enforces its invariants in PostgreSQL and is tested without any LLM in the process. See [ADR-0001](docs/adr/0001-postgres-truth-no-llm-in-core.md).

**Status: M2a (intake API and event delivery).** A payment submitted over HTTP is posted to a double-entry ledger by a worker, exactly once in effect. Risk flags (M2b), settlement and reconciliation are not built yet.

## What the database guarantees

These hold for any SQL the application role sends, not only through the services:

| Guarantee | Enforced by |
|---|---|
| An entry has at least two lines, and debits equal credits in each currency | deferred constraint triggers |
| Lines can only be added by the transaction that created the entry, even after a database restore | the same check |
| A protected account never goes negative, including under concurrent spending | the same check, after locking the accounts |
| A line or a payment uses its accounts' currency | composite foreign keys |
| A reversal mirrors an entry of an earlier transaction exactly, once, and never reverses a reversal | the check and a unique key |
| A payment awaits settlement exactly when it has an entry that moves exactly its money | deferred constraint triggers |
| A payment leaves `ACCEPTED` once, and nothing else about it changes | a trigger and column grants |
| A payment has at most one original entry | partial unique index |
| Every new payment and entry queues one event in the same transaction | triggers; the app cannot add or remove events |
| Changes to accounts, entries, payments and API keys are logged with the database login, and the log cannot be changed | triggers and privileges |
| Entries, lines, idempotency claims, payments and the audit log are never deleted or truncated | privileges and triggers |
| The server alone sets transaction ids, account, line, event and audit ids, and creation and posting times | column-level grants |

How the ledger is enforced, and what it does **not** protect against, is in [ADR-0003](docs/adr/0003-ledger-enforcement.md). The audit log's actor field is a claim the database records but cannot verify ([ADR-0005](docs/adr/0005-authentication-and-audit.md)).

The application chooses entry and payment ids (random UUIDs) and writes the outbox's delivery columns, including their times.

Each guarantee above has a test that removes its protection and shows the bad write succeeding. Where the protection is a column grant, a test holds the app role's privileges exactly instead. Every constraint and trigger that M2 adds has such a removal test too. The one exception is the order in which the ledger check locks accounts, which no test can force (see ADR-0003).

## How a payment flows

```
POST /v1/transactions  -> payment stored as ACCEPTED, event queued      (202)
relay                  -> sends the event id to a Redis stream
posting worker         -> journal entry + AWAITING_SETTLEMENT, in one transaction
```

Delivery is at least once and posting happens once in effect. A message carries only an event id, and PostgreSQL holds the record of unfinished work, so losing Redis costs a delay, not the work. An event gets at most five attempts, counting any that crashed, and is then dead-lettered to `vl:dlq` and the payment marked `FAILED`. A payment without enough funds is marked `REJECTED` at once. The design and its limits are in [ADR-0004](docs/adr/0004-event-delivery.md).

Until the risk worker arrives in M2b, nothing reads `vl:risk.evaluate`. That stream and the `veriledger_outbox_unprocessed` gauge grow with every posting, and once the stream passes 10,000 messages, events lost from it are no longer sent again.

Payments are not ordered: one that spends money sent by another may be rejected if it is posted first. Wait until the funding payment has posted.

## Prerequisites

- [uv](https://docs.astral.sh/uv/). It installs the pinned Python (3.13) itself.
- Docker with Compose v2.

## Quickstart

Copy `.env.example` to `.env` and replace every `change-me-*` password, using the same values inside the two database URLs. Then, one command per line (these also work in Windows PowerShell 5.1):

```
docker compose up -d --wait
uv sync --locked
uv run --env-file .env alembic upgrade head
uv run --env-file .env pytest
```

Run each of these in its own terminal:

```
uv run --env-file .env uvicorn veriledger.app:create_app --factory --host 127.0.0.1 --port 8000
uv run --env-file .env python -m veriledger.events relay
uv run --env-file .env python -m veriledger.events posting
```

Create two accounts and an API key. Each command prints the new id or token. The token is shown only once.

```
uv run --env-file .env python -m veriledger.ops create-account --code CASH --name Cash --type ASSET --currency INR
uv run --env-file .env python -m veriledger.ops create-account --code WALLET-1 --name "Wallet 1" --type LIABILITY --currency INR
uv run --env-file .env python -m veriledger.ops create-key --client-id demo --scope read --scope transactions:write
```

Deposit 500.00 (amounts are integer minor units) in PowerShell, with your own ids and token:

```
$headers = @{ Authorization = "Bearer <token>"; "Idempotency-Key" = "deposit-1" }
$body = @{ external_ref = "deposit-1"; kind = "PAYMENT"; debit_account_id = "<cash id>"; credit_account_id = "<wallet id>"; amount_minor = 50000; currency = "INR" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/transactions -Headers $headers -ContentType application/json -Body $body
```

Sending it again returns the same payment id, with its current state. `ops revoke-key --key-id <id>` revokes a key; the id is the middle part of the token.

## API

| Endpoint | Scope |
|---|---|
| `POST /v1/transactions` (needs `Idempotency-Key`) | `transactions:write` |
| `GET /v1/transactions/{id}`: state, entry id and history | `read` |
| `GET /v1/accounts/{id}/balance` | `read` |
| `GET /v1/accounts/{id}/ledger?after=&limit=` | `read` |
| `GET /health`, `/ready`, `/metrics` | none |

Errors are RFC 9457 problem documents with a stable `code` and a `trace_id` that also appears in the server log. Interactive documentation is at `/docs`.

Authorisation is coarse: any write key can move money between any two accounts, and any read key can read any account. A payment is visible only to the client that created it. This suits synthetic, single-tenant data and nothing else. The server speaks plain HTTP and is meant to stay on 127.0.0.1.

The ledger is paged by line id. Ids are assigned when a line is written, not when it commits, so a reader that follows the newest lines can miss one that committed late.

`/metrics` reports unpublished and unprocessed events, the oldest unpublished event's age, dead-lettered events, each stream's lag and pending count, and the length of the dead-letter stream.

## Using the ledger as a library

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

Tests rebuild the `veriledger_test` database from nothing on every run, and use and flush Redis database 15. Some start real API and worker processes, and kill some of them on purpose. Downgrading any other database refuses to drop tables that hold rows unless you pass `-x allow_data_loss=true`.

## Database roles

| Role | Used by | Can |
|---|---|---|
| `veriledger_admin` | Alembic, init script, the operator CLI's key commands | everything (superuser) |
| `veriledger_app` | API and workers, the operator CLI's account command | only what each migration grants. Not a superuser, owns nothing, cannot run DDL or disable triggers. Its sessions have lock, statement and idle timeouts |

The init script in `docker/postgres/initdb/` runs only when the data volume is empty. `docker compose down -v` resets it, deleting all local data.

## Known gaps

- **Balances can overflow.** Amounts and balances are 64-bit integers, and the API accepts any amount in that range. Very large payments can push an account that allows negative balances past it. Reading that account's balance then answers 500 until offsetting entries are posted ([ADR-0003](docs/adr/0003-ledger-enforcement.md)).
- **A reversal may name any payment.** Only original entries are checked against the payment they name. Nothing in the API posts reversals.

## Not measured

Throughput, delivery latency and the cost of the audit log and the ledger check have not been measured.

## Layout

```
src/veriledger/          config.py, db.py, app.py, audit.py, ops.py
src/veriledger/api/      keys, routes, problem details, metrics
src/veriledger/intake/   payment model and submission
src/veriledger/events/   outbox model, relay, consumer loop, posting handler
src/veriledger/ledger/   money, errors, models, posting service
migrations/              Alembic environment and revisions
tests/unit/              no database needed
tests/integration/       database rules, delivery, API, migrations, services
tests/concurrency/       lock races and storms
tests/property/          stateful property suite
docs/adr/                architecture decisions
```
