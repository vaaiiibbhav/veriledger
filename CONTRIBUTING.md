# Contributing

Setup and checks are in [docs/operations.md](docs/operations.md). Decisions are in [docs/adr/](docs/adr/): write an ADR before deviating from one.

## Ground rules

- **The financial core is correct on its own.** Machine learning may advise; it never decides and never writes to the ledger. Only `src/veriledger/risk/` imports scikit-learn, and `ledger/`, `intake/` and `events/` never import `risk/`.
- **Synthetic data only.** No real payment rails, no real personal data.
- **No new dependency** without saying what it replaces and why the standard library or an existing dependency will not do.
- **No abstraction with a single implementation.** Wait for the second case.
- **No number in the docs without a committed run** behind it. Otherwise write "not measured".

## Database

- Money is `BIGINT` minor units plus a `CHAR(3)` currency. Never floats.
- Ledger lines and the audit log are append-only. Corrections are reversal entries.
- Every schema change is an Alembic revision named `NNNN_slug.py`, with a working downgrade. A pushed revision is never edited. Trigger and function SQL is written inline in the revision, and a revision that replaces a function restores the previous body verbatim on downgrade.
- `veriledger_admin` runs migrations. The API and workers connect as `veriledger_app`, which owns nothing and cannot run DDL. Grant per table and per column, in the revision that creates the table.
- Lock accounts in ascending id order with `SELECT ... FOR NO KEY UPDATE`. Plain `FOR UPDATE` deadlocks with the journal lines' foreign-key locks ([ADR-0003](docs/adr/0003-ledger-enforcement.md)).
- READ COMMITTED plus explicit locks. The ledger refuses postings at any other isolation level.
- Idempotency and redelivery guards key on business identifiers, never on queue message ids.

## Tests

- The test suite is the argument. Every invariant has a test that fails when its enforcement is removed: an ordinary passing test that drops the protection inside a rolled-back transaction and shows the bad write succeeding. Protections that only matter across sessions commit a weakened function and restore it in `finally`.
- Never skip or xfail a failing test.
- Integration, concurrency and property tests run against real PostgreSQL and Redis, using only the `veriledger_test` database and Redis database 15.

## Security

- Secrets come from the environment only. `.env` is never committed; `.env.example` holds names and placeholders.
- Request bodies, uploaded files and model output are untrusted input.
- Error responses never include driver or stack-trace text.
- CI actions are pinned by commit SHA, and workflows default to `permissions: contents: read`.

## Git

Branches are `feat/<slug>`, `fix/<slug>` or `chore/<slug>`. Commits follow Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`, `refactor:`, `build:`, `ci:`, `chore:`), one logical change each, and a migration lands in the same commit as the code that uses it.
