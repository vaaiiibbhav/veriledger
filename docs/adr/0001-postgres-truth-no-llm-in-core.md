# ADR-0001: Postgres is the source of truth; no LLM in the financial core

**Status:** Accepted
**Date:** 2026-11-28
**Deciders:** Vaibhav Verma

## Context
VeriLedger's value is defensible correctness: invariants that the database enforces and that tests show breaking when the enforcement is removed. The Phase 1 plan (*VeriLedger — Architecture & Implementation Plan*, 34 pages) was reviewed before any code was written. The review kept its thesis but found correctness flaws, a bypassable enforcement model, speculative abstractions, and a scope that does not fit a solo, part-time schedule.

## Decision
1. PostgreSQL is the single source of truth. Every financial invariant is enforced in the database where possible, and each has a test.
2. No LLM package is a dependency of the financial core. A future `ai/` package may import the core; nothing in the core imports `ai/`. This will be enforced with ruff's `TID251` banned-api rule when `ai/` exists.
3. **Plan of record: M0–M4 plus a thin M6** (graph, 3 lookup tools, citation verification, interrupt/resume, read-only agent role). Guarded text-to-SQL, M5 (retrieval) and M7 (eval suite, dashboard, MCP) are optional backlog.
4. The amendments below are adopted. Each is implemented in the milestone shown.

| # | Amendment | Milestone |
|---|-----------|-----------|
| C1 | Use a transactional outbox (or a Postgres `SKIP LOCKED` queue, to be decided in an M2 ADR) instead of publishing to Redis "inside" a database transaction, which is impossible | M2 |
| C2 | Deduplicate on the business key: partial `UNIQUE journal_entry(transaction_id) WHERE reverses_entry_id IS NULL`, plus a conditional state transition. `processed_event` alone does not catch republished messages | M1/M2 |
| C3 | Remove the `POSTING` state and its sweeper; collapse `POSTED → AWAITING_SETTLEMENT`. Single-transaction posting means a crash can never leave `POSTING` visible | M1/M2 |
| C4 | Idempotency key row written in the same transaction as the work. No `IN_PROGRESS` state and no stale-key reaper; concurrent duplicates wait on the unique index, then replay | M1 |
| C5 | Deferred check that every journal entry has at least 2 lines. A line-level trigger never fires for an empty entry | M1 |
| C6 | Role split: `veriledger_admin` for migrations; a non-owner, non-superuser `veriledger_app` at runtime, with no UPDATE, DELETE or TRUNCATE on ledger tables. A superuser could disable triggers through `session_replication_role` | M0 roles, M1 grants |
| C7 | Trigger and constraint SQL inline in each Alembic revision, never read from a mutable `invariants.sql` | M1 |
| C8 | Document that I4 (overdraft) lives in the posting function or the deferred trigger; a CHECK cannot see balances | M1 |
| C9 | M0 ships real tests: pytest exits 5 on an empty suite, which fails CI | M0 |
| C10 | Balances come from a derived view. A cached balance only after a committed benchmark shows the need | M1 |
| C11 | Replace xfail "companion" tests with ordinary tests that remove the protection in a rolled-back transaction and assert the violation | M1 |
| C12 | LangGraph checkpointer tables in a separate `agent` schema, excluded from autogenerate. The agent role writes only there | M6 |
| C13 | The API records a decision and enqueues it; the agent worker resumes the graph as `veriledger_agent`, never inside the API process | M6 |

Also adopted:
- Security: S2–S6. The capability boundary, not prompt delimiters, is the injection control. Drop the unenforced network-egress claim. Bind ports to 127.0.0.1. Pin CI actions by SHA. Revisit JWT password flow against hashed API keys at M1.
- Simplifications: A1–A7. No `StreamConsumer` interface, no LLM-provider interface until a second provider exists, no Grafana or metrics in M0, packages created only when their milestone arrives, compose as the only way Postgres is run, no Postgres MCP, no `core/` grab-bag.

## Options Considered

### Option A: Implement the Phase 1 plan as written
| Dimension | Assessment |
|-----------|------------|
| Complexity | High (11 states, 13 modules, 3 ways to run Postgres) |
| Correctness risk | High (dual write, bypassable triggers) |
| Schedule fit | Poor (M7 unrealistic part-time) |

### Option B: Keep the thesis, apply the amendments, cut scope to M0–M4 plus a thin M6
| Dimension | Assessment |
|-----------|------------|
| Complexity | Medium |
| Correctness risk | Lower; each fix has a test |
| Schedule fit | Realistic, about 8–10 weeks for M0–M4 (an estimate, not measured) |

## Trade-off Analysis
Option B gives up breadth (retrieval, dashboard, MCP) for a core whose claims survive review. A finished, tested core is the stronger portfolio artefact. The optional milestones stay possible later.

## Consequences
- Easier: defending each invariant in an interview, because each has an enforcing mechanism and a test that fails without it.
- Harder: an outbox and relay add a component in M2.
- Revisit: the outbox vs `SKIP LOCKED` queue choice at the start of M2; the auth model at M1; optional milestones after M4.

## Action Items
1. [x] Record the amendments (this ADR).
2. [x] Write the M2 ADR on outbox vs Postgres queue before any event code ([ADR-0004](0004-event-delivery.md)).
3. [x] Write the ADR on authentication before building the API surface ([ADR-0005](0005-authentication-and-audit.md); M1 had no API).
