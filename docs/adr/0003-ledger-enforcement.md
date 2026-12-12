# ADR-0003: How the database enforces the ledger

**Status:** Accepted
**Date:** 2026-11-28
**Deciders:** Vaibhav Verma

## Context
M1 builds the ledger core that [ADR-0001](0001-postgres-truth-no-llm-in-core.md) promises: invariants enforced in PostgreSQL, each with a test that shows the violation succeeding once the protection is removed. The enforcement has to hold against the application role issuing any SQL it likes, not only against the posting service.

## Decision

### One check function, run by two deferred constraint triggers
`ledger_check_entry` (revision 0003, revised in 0005) verifies a new entry: it was created by this transaction, has at least two lines, balances per currency, and leaves no protected account negative. For a reversal it also checks that the original comes from an earlier transaction, is not itself a reversal, and is mirrored exactly.

It runs from a deferred trigger on `journal_entry` (which catches an entry with no lines) **and** one on `journal_line`. The second is not redundant. Any role may run `SET CONSTRAINTS ALL IMMEDIATE`, which runs a pending check early; with only the entry trigger, lines added afterwards would never be checked.

### An entry is open only in the transaction that created it
That transaction is recognised by two server-set columns together: `created_xact` (its id) and `posted_at` (its start time, `now()`). The id alone is not enough, because transaction ids start again after a logical restore into a new cluster, so an old entry could look open. Once its transaction commits, an entry is sealed: no line can be added to it.

A reversal must target a sealed entry. Revision 0003 missed this: in one transaction, a reversal could be checked early and lines then added to its original. Those lines re-check only the original, so the reversal would commit without mirroring it. The rule is written as "the original is not from this transaction", not as `<` on ids or start times. Tests show `<` would refuse two legitimate reversals: of an entry committed after the reversing transaction began, and of an entry restored from another cluster.

### Accounts are locked `FOR NO KEY UPDATE`, in id order, at commit
The foreign key on each line takes a `KEY SHARE` lock on its account. `FOR UPDATE` conflicts with that, so two postings sharing an account would each wait for the other: a deadlock. `FOR NO KEY UPDATE` does not conflict with `KEY SHARE`, but does conflict with itself, so committers to one account still run one at a time. The balance is read in a separate statement after the lock, in a `VOLATILE` function, so it sees what the previous holder committed. The service posts one entry per transaction, so locks are always taken in one ordered step.

### Postings must run at READ COMMITTED
The check refuses any other isolation level. Under `REPEATABLE READ` the balance would come from a snapshot taken before the lock wait. Locking a row without updating it raises no serialization error, so two spends of the same money would both commit.

### Declarative constraints where they suffice
- A line uses its account's currency: composite foreign key `(account_id, currency)`.
- One reversal per entry: `UNIQUE (reverses_entry_id)`.
- One claim per idempotency key: the registry's primary key.

### Append-only, in two layers
The application role has no UPDATE, DELETE or TRUNCATE. Triggers refuse those operations for every role, the owner included. INSERT is granted by column on every table, so the server alone sets ids, timestamps and transaction ids (`created_xact` and `posted_at` on entries, the identity `id` on lines, `id` and `created_at` on accounts, `created_at` on claims; revision 0006). The app role has no privilege on any sequence.

### Downgrades never drop data silently
A downgrade that would drop a populated table refuses unless run with `-x allow_data_loss=true`. It locks the table before looking, so a row committed while it waits is still seen.

### Idempotency
The registry is its own table, written in the same transaction as the entry, with a deferred foreign key so the key can be claimed first. A concurrent duplicate waits on the primary key until the first request ends. Only successful postings are recorded, so a failed request leaves its key free; retrying it cannot post twice, because nothing was posted.

### Balances
`v_account_balance` is the only definition of a balance, and the check reads it too. It is queried one account at a time so that the filter reaches the line index.

## What this does not protect against
- **A database superuser** can disable or drop any of this. `veriledger_admin` runs migrations only (ADR-0002).
- **Authorisation.** The database enforces double-entry, not who may move money. A compromised application role could open an account that allows negative balances and post balanced entries out of it.
- **Idempotency is a property of the posting service.** The database does not require every entry to have a registry row, so SQL that bypasses the service can post without one.
- **Overflow.** An account that allows negatives is never summed by the check, so lines can push its lifetime balance past BIGINT. Reading that account's balance, or the whole view, then fails until the lines are reversed. A protected account fails safe with the same error. Since revision 0011 a line carries at most 10^12 minor units, so this takes more than nine million of the largest lines in one direction.
- **Lock waits.** A transaction that runs its checks early and then sits idle holds its accounts' locks, and other postings to them wait. Session timeouts for the app role (`idle_in_transaction_session_timeout`, `lock_timeout`) belong with the M2 API.
- **The app role can change its own session defaults** (`ALTER ROLE ... SET`). That can only make its own postings fail: the isolation guard refuses other levels, and the checks fix their own `search_path`.

## Costs and limits
- The check runs once per line and sums each account's history. That is quadratic in the lines of one entry, and each posting gets slower as an account's history grows.
- Committers to a busy account (a platform cash account, for example) run one at a time.
- Neither has been measured. Balances are materialised only when a committed benchmark shows the need (ADR-0001, C10).
- Rule violations surface at COMMIT. The service maps constraint names to domain errors.
- Locking accounts in id order is what rules out a lock-order deadlock between two postings that share accounts. No test can show this: removing `ORDER BY` from the lock query keeps every test green, because at these sizes the planner happens to lock in the same order anyway.

## Deferred
| What | To | Note |
|---|---|---|
| HTTP endpoints, authentication and its ADR | M2 | ADR-0001 expected the authentication decision at M1; M1 has no API surface |
| `audit_log` (I8) | M2 | Until then each entry records its `actor` in the append-only journal |
| C2 (unique business key) and C3 (states) | M2 | There is no transaction entity before intake exists |
| Idempotency-key expiry, cached balances, benchmarks | Not scheduled | |

## Consequences
- Easier: each guarantee can be shown by running one test, and its removal by another.
- Harder: part of the logic is PL/pgSQL, which mypy cannot check. It is one check function and three small trigger functions, tested branch by branch.
- A new revision that changes the check function must copy its full body and restore the old one on downgrade.
