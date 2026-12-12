# ADR-0005: Hashed API keys, a trigger-written audit log and app-role timeouts

**Status:** Accepted
**Date:** 2026-11-29
**Deciders:** Vaibhav Verma

## Context
M2 adds the first API that can move money. [ADR-0001](0001-postgres-truth-no-llm-in-core.md) asked for the JWT password flow to be weighed against hashed API keys, and [ADR-0003](0003-ledger-enforcement.md) deferred authentication, the audit log (invariant I8) and app-role timeouts to this milestone. Clients are programs. There are no human users, sessions or password resets. All data is synthetic.

## Decision

### API keys
- A request carries `Authorization: Bearer vl_<key id>_<secret>`. The key id is 16 hex characters. The secret is 256 random bits as 64 hex characters.
- `api_key` stores the SHA-256 of the secret, never the secret. The comparison uses `hmac.compare_digest`. A slow password hash is not needed: it protects guessable secrets, and this one is random.
- A key has one `client_id` and a set of scopes: `read`, `transactions:write`. A client id may not start with `system:`, which is reserved for workers.
- Revoking sets `revoked_at`. The app role can only read the table.

### Operator CLI
`python -m veriledger.ops` creates and revokes keys and creates accounts. API and worker code never import it. Account creation uses the app URL. Key and threshold commands need the admin URL. This widens the rule "the admin role runs migrations only" to one offline exception, run by hand: no API or worker code may use the admin login, and tests hold the real processes to that.

### Audit log
- `audit_log` is written only by `SECURITY DEFINER` triggers: on accounts, journal entries and API keys, and, as their tables arrive, on payments, risk flags and rule configuration.
- Each row records the time, the database login (`session_user`, which the app role cannot change), the claimed actor, the operation, the table, the row's key, and the row before and after. Key hashes are left out.
- The claimed actor is the transaction-local setting `veriledger.actor`. The database records it but cannot verify it: whoever holds the app's database login can write any value there. `db_role` is the part the database vouches for.
- Append-only in both layers, like the journal. The app role may only read it.

### Timeouts
Set for the app role in each database by a migration: `lock_timeout` 5 s, `statement_timeout` 10 s, `idle_in_transaction_session_timeout` 15 s. These are starting values and are not tuned. They are defaults, not a security boundary. A session may change its own settings, and the app role may change its own defaults for every later session (`ALTER ROLE ... IN DATABASE ... SET`). It can switch the timeouts off that way. It can also set `default_transaction_isolation` to `serializable`: the ledger refuses postings at that level, so queued payments would then use their attempts and end as `FAILED`.

## Options considered

### Option A: JWT with a password login
| Dimension | Assessment |
|-----------|------------|
| Complexity | High: password storage, a password hashing dependency, signing keys, expiry, refresh |
| Correctness risk | Higher: token validation has well-known pitfalls |
| Revocation | Hard before expiry without a server-side list |
| Fit | Built for human sign-in, which does not exist here |

### Option B: Hashed API keys (chosen)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Low: standard library only |
| Correctness risk | Low |
| Revocation | Immediate: one row, read on every request |
| Fit | Built for programs |

## Trade-off analysis
Option B needs no new dependency and no password store, and revocation is immediate. It costs one database read per request and gives no expiry or delegation. Nothing needs either yet.

## Consequences
- **Authorisation is coarse.** Any write key can move money between any two accounts. Any read key can read any account and every risk flag, and a flag's evidence names the payment, account, counterparty and amount. Only `GET /v1/transactions/{id}` is limited to the client that created the payment. Acceptable only for synthetic, single-tenant data, and the reason `/v1` is not exposed publicly.
- No expiry, rotation schedule, rate limiting or sign-in audit.
- The API serves plain HTTP on 127.0.0.1. Anywhere else, a bearer key needs TLS in front of it.
- The audit log only grows, and every audited insert writes one more row. The cost is not measured.
- A database superuser can still change the audit log by disabling its triggers.
