# VeriLedger

[![CI](https://github.com/vaaiiibbhav/veriledger/actions/workflows/ci.yml/badge.svg)](https://github.com/vaaiiibbhav/veriledger/actions/workflows/ci.yml)

A double-entry ledger with payment intake, reliable event delivery, advisory risk flags, bank settlement reconciliation and review cases with two-person approval, built on PostgreSQL and Redis. PostgreSQL itself refuses an unbalanced or overdrawn posting, even from SQL that bypasses the application, and every such rule has a test that removes it and shows the bad write getting through. All data is synthetic.

## How a payment flows

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant P as PostgreSQL
    participant R as Relay
    participant S as Redis Streams
    participant W as Posting worker
    participant K as Risk worker
    participant Q as Reconciliation worker
    C->>A: POST /v1/transactions
    A->>P: payment ACCEPTED + outbox event (one transaction)
    A-->>C: 202 Accepted
    R->>P: claim unsent events
    R->>S: event id
    S->>W: event id
    W->>P: journal entry + AWAITING_SETTLEMENT (one transaction)
    R->>S: new entry's event id
    S->>K: event id
    K->>P: advisory flags, if any
    Note over P: later, an operator imports the bank's settlement file
    R->>S: file's event id
    S->>Q: event id
    Q->>P: matches, fee entries, exceptions, SETTLED (one transaction)
```

1. The API validates a payment, stores it as `ACCEPTED` and answers `202`. A trigger queues an outbox event in the same transaction.
2. The relay sends the event's id to a Redis stream. PostgreSQL stays the record of unfinished work, so losing Redis costs a delay, not data.
3. The posting worker writes the journal entry and moves the payment to `AWAITING_SETTLEMENT` in one transaction, or marks it `REJECTED` if funds are short. A payment that touches no account held at a bank has nothing outside to confirm it, and goes straight to `SETTLED`. Delivery is at least once, and posting happens once in effect: the guards key on business ids, never on message ids.
4. The risk worker runs two SQL rules and an Isolation Forest over the new payout and may add flags for a person to review. A flag never blocks, delays or reverses money.
5. The bank's settlement file is checked whole before anything is stored, then matched to the payments in set-based SQL: by reference, within a fee tolerance (the fee is posted as its own entry), or by amount and date when the pair is unique. Whatever does not agree becomes an exception for a person; nothing is guessed.
6. Every flag and every exception opens a case. A person labels a flag, or proposes what to do about an exception's money: match the line to a payment and post the difference, write the line off, or reverse a payment the bank never settled. A second person approves the proposal, and only then does the money move.

## What the database guarantees

These hold for any SQL the application's role sends, not only through the services:

| Guarantee | Enforced by |
|---|---|
| Every entry balances in each currency and has at least two lines | deferred constraint triggers |
| A protected account never goes negative, including under concurrent spending | the same check, after locking the accounts in id order |
| An entry is sealed once its transaction commits, even after a restore | the same check |
| A reversal mirrors an earlier entry exactly, once, under the same payment | the check and a unique key |
| A payment awaits settlement exactly when an entry moves exactly its money, and it has at most one | triggers and a partial unique index |
| A payment leaves `ACCEPTED` once, and nothing else about it changes | a trigger and column grants |
| Every new payment and entry queues one event in its own transaction | triggers |
| Entries, lines, payments, the audit log, risk flags and cases are never deleted, and lines, the log, cases, decisions and approvals never change | privileges and triggers |
| A bank line is matched at most once, and a payment settled at most once | unique indexes |
| A match moves the same account, currency and direction as its payment, and any difference is a posted fee within tolerance | a deferred check |
| Every line of a reconciled file has a match or exactly one exception | a deferred check when the run commits |
| Every flag and exception has exactly one case, and a case at most one final decision, of an outcome its kind allows | triggers, checks and partial unique indexes |
| Money moves on a case only when a client other than the proposer's approves, and then exactly as proposed | a trigger, and a deferred check of the approval's entry, match and payment state |
| Every change to accounts, entries, payments, keys, flags, thresholds, settlement records and cases is logged | triggers; the app can only read the log |

The application connects as a role that owns nothing and cannot run DDL. What this does **not** protect against is listed in [ADR-0003](docs/adr/0003-ledger-enforcement.md).

## Design decisions

| Decision | Why | ADR |
|---|---|---|
| Invariants live in PostgreSQL, checked at commit | Every code path, including a bug or a script, meets the same rules | [0001](docs/adr/0001-postgres-truth-no-llm-in-core.md), [0003](docs/adr/0003-ledger-enforcement.md) |
| READ COMMITTED plus `FOR NO KEY UPDATE` on accounts, in id order | No retry loops; plain `FOR UPDATE` deadlocks with the lines' foreign-key locks | [0003](docs/adr/0003-ledger-enforcement.md) |
| Transactional outbox relayed to Redis Streams | No event is lost between commit and publish, and Redis holds nothing that cannot be rebuilt | [0004](docs/adr/0004-event-delivery.md) |
| Hashed API keys and a trigger-written audit log | No password store or token library; the log records the database login, not what the app claims | [0005](docs/adr/0005-authentication-and-audit.md) |
| Risk is advice, in its own process | A model can be wrong, so it may flag but never touch money | [0006](docs/adr/0006-advisory-risk.md) |
| Settlement files matched in one SQL transaction, by command, not over HTTP | A run either ends every line or changes nothing, and the public API gains no write path | [0008](docs/adr/0008-settlement-and-reconciliation.md) |
| A second person approves anything that moves money, and the database checks what the approval did | One key cannot write money off, and an approval does exactly what was proposed | [0009](docs/adr/0009-cases-and-decisions.md) |
| A public read-only page, not a public API | Visitors see real postings without a key that could move money | [0007](docs/adr/0007-deployment.md) |

## Results

**Risk rules and the model** on one [committed synthetic run](eval/runs/risk-seed2026-6df65a8.json) (seed 2026, 5,070 planted payouts on 153 accounts, starting thresholds):

| Flagged by | Against | Counted per | Caught | False positives | Precision | Recall |
|---|---|---|---|---|---|---|
| `DUPLICATE_PAYOUT` | planted repeats | payout | 20 of 24 | 5 | 0.80 | 0.83 |
| Isolation Forest | planted repeats | payout | 0 of 24 | 51 | 0.00 | 0.00 |
| `VELOCITY_SPIKE` | planted spikes | account | 25 of 29 | 5 | 0.83 | 0.86 |
| Isolation Forest | planted spikes | account | 15 of 29 | 24 | 0.38 | 0.52 |

The generator plants cases built to slip past each rule and look-alikes it cannot tell apart, so these ratios show which planted patterns are caught. They say nothing about real fraud. The patterns were built for the rules, and the model is measured on their ground: it is fitted on the same unlabelled payouts and flags those above the 99th percentile of its scores, 51 here, so it flags about 1 in 100 whatever is planted. It finds no repeats, because no feature compares a payout with an earlier one to the same payee. Of its 51 flags, 19 were also flagged by a rule.

**Reconciliation** on one [committed synthetic run](eval/runs/reconciliation-seed2026-07194e1.json) (seed 2026): 10,400 planted cases across 10,200 payments and two files, each case one the rules decide exactly (exact, fee, mismatch, a second line, unreferenced, ambiguous, no payment, late, absent). All 10,400 ended as expected. The first file, 10,000 lines, took 0.93 s to import and 6.41 s to reconcile on the machine below.

**Throughput** on one [committed run](eval/runs/benchmark-b3a5a34.json): 2,000 payments sent by 8 client threads to one API process, on one Windows machine with 16 CPUs, PostgreSQL and Redis running in Docker Desktop.

| Step | Rate | p50 | p95 | p99 |
|---|---|---|---|---|
| The API accepts a payment | 184 a second | 43 ms | 53 ms | 62 ms |
| The worker posts it | 57 a second | | | |
| Wait from accepted to posted | | 13.4 s | 23.0 s | 23.9 s |

One posting worker runs, and every payment draws on the same cash account, which each posting locks, so postings happen one at a time. The API accepts about three times faster, so the wait is time in the queue during the burst. More posting workers would still queue on this one account; for payments that share no account they should help, which is not measured. This describes one machine, not a production capacity.

## Run it

You need [uv](https://docs.astral.sh/uv/) and Docker. Copy `.env.example` to `.env` and set the passwords, then:

```
docker compose up -d --wait
uv sync --locked
uv run --env-file .env alembic upgrade head
uv run --env-file .env pytest
```

Starting the API and workers, creating accounts and keys, sending payments, and deploying with `compose.prod.yaml`: [docs/operations.md](docs/operations.md). Endpoints and errors: [docs/api.md](docs/api.md).

## Limits

- **Authorisation is coarse.** Any write key can move money between any two accounts. Fine for synthetic, single-tenant data, which is why the public demo does not expose `/v1`.
- **Payments are not ordered.** A payment that spends money from another may be rejected if it posts first.
- **Some payouts are never scored.** A dead-lettered risk event, or one evaluated while the model is off, gets no model flag later.
- **New accounts are flagged for days** by the velocity rule, about their first 57 hours at five payouts an hour (from the formula, not measured).
- **Balances are summed from lines** on every posting. Materialising them waits for a benchmark that shows the need.
- **A client id stands for a person.** The two-person rule compares clients, so two keys of one client count as one person, and any `cases:write` key may decide any case.
- **A decided case is final.** Undoing a wrong decision would need its entries reversed and the case reopened, which nothing does. On the demo, nobody decides, so cases accumulate.
- **No partial settlement or chargebacks.** One payment settles against one bank line, and a payment the bank never settles can only be reversed whole.

Smaller gaps are recorded in each ADR's consequences.

## Layout

```
src/veriledger/ledger/   money, models, posting service
src/veriledger/intake/   payment submission
src/veriledger/events/   outbox, relay, consumer loop, posting worker
src/veriledger/api/      keys, routes, problem details, metrics
src/veriledger/risk/     rule SQL, the model, the risk worker
src/veriledger/reconciliation/  settlement file parsing, matching, the reconciliation worker
src/veriledger/cases/    cases, decisions and approvals, and what an approval does to money
src/veriledger/demo/     the read-only demo page and its traffic generator
migrations/              every schema rule, as Alembic revisions
docker/                  database init scripts and the Caddy configuration
eval/                    risk and reconciliation evaluations, benchmark, committed runs
tests/                   unit, integration, concurrency and property suites
docs/                    ADRs, API and operations
```

## Licence

[MIT](LICENSE)
