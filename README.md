# VeriLedger

Financial risk, reconciliation and audit platform. Synthetic data only.

VeriLedger is built as a correct ledger first and an AI investigator second. The financial core enforces its invariants in PostgreSQL and is tested without any LLM in the process. See [ADR-0001](docs/adr/0001-postgres-truth-no-llm-in-core.md).

**Status: M2 (intake, event delivery and advisory risk flags).** A payment submitted over HTTP is posted to a double-entry ledger by a worker, exactly once in effect. Afterwards two rules and an Isolation Forest may flag it for a person to check. Settlement and reconciliation are not built yet.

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
| Changes to accounts, entries, payments, API keys, risk flags and thresholds are logged with the database login, and the log cannot be changed | triggers and privileges |
| Entries, lines, idempotency claims, payments, the audit log and risk flags are never deleted or truncated | privileges and triggers |
| The server alone sets transaction ids, account, line, event, audit and flag ids, and creation, posting and detection times | column-level grants |
| A risk flag is a rule's (a code, no score) or the model's (a score in (0, 1], no code), never both | check constraints |
| An entry has at most one flag for each rule and at most one model flag | unique constraint and index |
| The application reads risk thresholds and cannot change them | privileges |

How the ledger is enforced, and what it does **not** protect against, is in [ADR-0003](docs/adr/0003-ledger-enforcement.md). The audit log's actor field is a claim the database records but cannot verify ([ADR-0005](docs/adr/0005-authentication-and-audit.md)).

The application chooses entry and payment ids (random UUIDs) and writes the outbox's delivery columns, including their times.

Each guarantee above has a test that removes its protection and shows the bad write succeeding. Where the protection is a column grant, a test holds the app role's privileges exactly instead. Every constraint and trigger that M2 adds has such a removal test too. The one exception is the order in which the ledger check locks accounts, which no test can force (see ADR-0003).

## How a payment flows

```
POST /v1/transactions  -> payment stored as ACCEPTED, event queued      (202)
relay                  -> sends the event id to a Redis stream
posting worker         -> journal entry + AWAITING_SETTLEMENT, in one transaction
relay                  -> sends the new entry's event to a second stream
risk worker            -> the rules, then the model, which may add flags
```

Delivery is at least once and posting happens once in effect. A message carries only an event id, and PostgreSQL holds the record of unfinished work, so losing Redis costs a delay, not the work. An event gets at most five attempts, counting any that crashed, and is then dead-lettered to `vl:dlq` and the payment marked `FAILED`. A payment without enough funds is marked `REJECTED` at once. The design and its limits are in [ADR-0004](docs/adr/0004-event-delivery.md).

Payments are not ordered: one that spends money sent by another may be rejected if it is posted first. Wait until the funding payment has posted.

## Risk flags

A flag is advice. It never blocks, delays or reverses a posting, and nothing acts on it. The risk worker is a process of its own, and the ledger, intake and posting code never load it. The design and its limits are in [ADR-0006](docs/adr/0006-advisory-risk.md).

| Rule | Flags a payout when | Starting thresholds, not tuned |
|---|---|---|
| `DUPLICATE_PAYOUT` | it repeats an earlier payout: same account, counterparty, currency and amount, within the window | window 10 minutes |
| `VELOCITY_SPIKE` | the hour that ends with it holds at least the minimum number of payouts from the account, and more than the multiple of the account's usual number per hour | window 1 hour, history 7 days, minimum 5, multiple 3 |

Both ignore reversed payouts, and miss no pair or spike because of the order events arrive in (see ADR-0006 for what order can still change). An Isolation Forest also scores INR payouts, and flags those above the 99th percentile of its training scores. Each payout is described by the account's payouts in the 30 days before it. The model trains in memory on the last 30 days, stays off below 256 payouts, and its quality is **not measured**.

Change a threshold with the operator CLI, which uses the admin login. The change is audited, and every flag keeps the thresholds that raised it:

```
uv run --env-file .env python -m veriledger.ops set-threshold --rule VELOCITY_SPIKE --set min_count=8
```

### What the rules catch on planted data

One [committed run](eval/runs/risk-rules-seed2026-ba63d1c.json) (the same counts as [the run for the first rule versions](eval/runs/risk-rules-seed2026-8898a0d.json)): seed 2026, 5,070 payouts planted on 153 accounts, at the starting thresholds.

| Rule | Counted per | Planted positives caught | False positives | Precision | Recall |
|---|---|---|---|---|---|
| `DUPLICATE_PAYOUT` | payout | 20 of 24 | 5 | 0.80 | 0.83 |
| `VELOCITY_SPIKE` | account | 25 of 29 | 5 | 0.83 | 0.86 |

The generator plants cases the rules should get wrong, so these ratios follow from its mix. The misses are the patterns built to slip past: a resubmission after the window, and a drain whose payouts are more than twenty minutes apart. The false positives are look-alikes that a rule cannot tell apart: a legitimate repeat order, and a new merchant's first busy hour. This shows which planted patterns each rule catches. It says nothing about real payments.

To run it again (it writes to `eval/runs/` only from a clean working tree, and needs the test database, which the test suite leaves ready):

```
uv run --env-file .env python eval/risk_eval.py --seed 2026
```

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
uv run --env-file .env python -m veriledger.risk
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

To see a flag, pay the same payee the same amount twice. Once the deposit has posted, send two payouts, then read the flags:

```
foreach ($n in 1, 2) {
  $headers = @{ Authorization = "Bearer <token>"; "Idempotency-Key" = "payout-$n" }
  $body = @{ external_ref = "payout-$n"; kind = "PAYOUT"; debit_account_id = "<wallet id>"; credit_account_id = "<cash id>"; amount_minor = 1500; currency = "INR"; counterparty_ref = "vendor-7" } | ConvertTo-Json
  Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/transactions -Headers $headers -ContentType application/json -Body $body
}
(Invoke-RestMethod -Uri http://127.0.0.1:8000/v1/risk/signals -Headers @{ Authorization = "Bearer <token>" }).signals
```

## API

| Endpoint | Scope |
|---|---|
| `POST /v1/transactions` (needs `Idempotency-Key`) | `transactions:write` |
| `GET /v1/transactions/{id}`: state, entry id and history | `read` |
| `GET /v1/accounts/{id}/balance` | `read` |
| `GET /v1/accounts/{id}/ledger?after=&limit=` | `read` |
| `GET /v1/risk/signals?rule=&payment_id=&after=&limit=`: risk flags | `read` |
| `GET /health`, `/ready`, `/metrics` | none |

Errors are RFC 9457 problem documents with a stable `code` and a `trace_id` that also appears in the server log. Interactive documentation is at `/docs`.

Authorisation is coarse: any write key can move money between any two accounts, and any read key can read any account and every risk flag. A payment is visible through `/v1/transactions` only to the client that created it, but any read key sees every flag, with the payment id, account, counterparty and amount in its evidence. This suits synthetic, single-tenant data and nothing else. The server speaks plain HTTP and is meant to stay on 127.0.0.1.

The ledger is paged by line id, and risk flags by flag id. Ids are assigned when a row is written, not when it commits, so a reader that follows the newest rows can miss one that committed late.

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
| `veriledger_admin` | Alembic, init script, the operator CLI's key and threshold commands (and tests, on the test database only) | everything (superuser) |
| `veriledger_app` | API and workers, the operator CLI's account command | only what each migration grants. Not a superuser, owns nothing, cannot run DDL or disable triggers. Its sessions have lock, statement and idle timeouts |

The init script in `docker/postgres/initdb/` runs only when the data volume is empty. `docker compose down -v` resets it, deleting all local data.

## Known gaps

- **Balances can overflow.** Amounts and balances are 64-bit integers, and the API accepts any amount in that range. Very large payments can push an account that allows negative balances past it. Reading that account's balance then answers 500 until offsetting entries are posted ([ADR-0003](docs/adr/0003-ledger-enforcement.md)).
- **A reversal may name any payment.** Only original entries are checked against the payment they name. Nothing in the API posts reversals.
- **A very large payout may not be flagged.** Neither rule looks at amounts, and the model does not score a value beyond its training range as more unusual than the extremes it trained on.
- **Some payouts are never evaluated or scored.** A dead-lettered risk event gets no flags until it is replayed by hand, and a payout evaluated while the model is off or failing is not scored later.
- **Risk work grows with the data it reads.** A rule evaluation reads all of the account's payouts, scoring reads its last 30 days, and training reads every INR payout of the last 60 days into memory. All of it is linear, and tested on busy accounts with the least memory PostgreSQL allows, but where it reaches the 10 second statement timeout has not been measured.
- **New accounts are flagged for days.** An account's time before its first payout counts as quiet history, so one that steadily makes five or more payouts an hour is flagged for about its first 57 hours (from the formula; not measured).
- **What order can change.** No flag is missed because of commit order, but while older payouts are uncommitted a velocity flag can be raised that a later evaluation would not raise, and a duplicate flag can name a different earlier payout. Flags are never revised.
- **"Advice only" is a property of the code.** The risk worker uses the same database role as posting. A test shows it writes only flags, but the role could do more.
- **Flags cannot be closed.** Cases and dispositions come in M4.

## Not measured

Throughput, delivery latency, the cost of the audit log and the ledger check, the model's quality and training time, and how fast the rules run have not been measured.

## Layout

```
src/veriledger/          config.py, db.py, app.py, audit.py, ops.py
src/veriledger/api/      keys, routes, problem details, metrics
src/veriledger/intake/   payment model and submission
src/veriledger/events/   outbox model, relay, consumer loop, posting handler
src/veriledger/ledger/   money, errors, models, posting service
src/veriledger/risk/     rules and their SQL, the model, the risk worker
eval/                    history seeding, the rule evaluation and its committed runs
migrations/              Alembic environment and revisions
tests/unit/              no database needed
tests/integration/       database rules, delivery, API, migrations, services
tests/concurrency/       lock races and storms
tests/property/          stateful property suite
docs/adr/                architecture decisions
```
