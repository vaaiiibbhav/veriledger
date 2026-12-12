# ADR-0004: A transactional outbox in Postgres, relayed to Redis Streams

**Status:** Accepted
**Date:** 2026-11-29
**Deciders:** Vaibhav Verma

## Context
From M2 a payment is accepted over HTTP and posted to the ledger later. The posting must happen exactly once in effect, however often a message is delivered and wherever a process dies. [ADR-0001](0001-postgres-truth-no-llm-in-core.md) (C1) rules out publishing to Redis "inside" a database transaction, which is impossible, and asks for a transactional outbox or a Postgres `SKIP LOCKED` queue.

Two facts about Redis in this stack, observed on `redis:8.10.3` before this decision:
- `XTRIM MAXLEN 1` discarded two delivered but unacked messages.
- It saves RDB snapshots only (`appendonly no`, and compose gives it no volume). By configuration a successful `XADD` is not durable. Loss after a crash was not tested.

`XAUTOCLAIM` also returns no delivery count.

## Decision

**Postgres holds the record of unfinished work. Redis only carries the news that there is some.**

### The outbox
- `outbox_events` has one row per `(topic, aggregate_id)`. `SECURITY DEFINER` triggers write it when a payment is accepted (`txn.accepted`) and when a journal entry is inserted (`risk.evaluate`), and, since ADR-0008, when a settlement file is imported (`settlement.received`), so every writer emits the event in its own transaction, including SQL that bypasses the services.
- The app role may read the table and update only the delivery columns. It cannot insert, delete or rewrite an event.

### The relay
- In one transaction: claim unpublished rows `FOR UPDATE SKIP LOCKED`, `XADD` each, set `published_at`, commit. A crash in between publishes again, so delivery is at least once.
- A message carries the event id and nothing else. Consumers load everything from Postgres. An unknown id is logged and dropped.
- Streams have no length cap.
- **Re-drive:** an event is published again only if it is neither processed nor dead-lettered, was published longer ago than a set interval, and has no message on its stream. A message that waits to be delivered, or is pending until it is reclaimed, is not lost, and a copy of it would use up an attempt early. Lost and trimmed messages are no longer on the stream, however much other traffic is. A stream over 10,000 messages is left alone until it is shorter. A consumer that finds its stream or group missing creates it from the beginning, so nothing sent meanwhile is skipped.
- No ordering is promised, and no consumer may need it.

### Consumers
One consumer group per stream. For each delivery, the worker first takes a session-level advisory lock on the event id and keeps it until it is done with the message. A worker that cannot take it leaves its message unacked. A worker that dies loses its session, and the lock with it. Then:
1. Count the attempt in its own committed transaction. If the event is already processed or dead-lettered, ack.
2. In a second transaction, lock the event row, check again that it is open, run the handler and set `processed_at`.
3. `XACK` and `XDEL`, only after that commit.

The advisory lock is needed because steps 1 and 2 are separate transactions. Without it, another message for the same event could count a sixth attempt between them and dead-letter a payment that was about to post.

An unacked message is reclaimed with `XAUTOCLAIM`. An event is dead-lettered when its fifth attempt fails, or, without running the handler again, when the count passes five because earlier handlers never finished. The dead letter goes to `vl:dlq` before the commit that records it, so a crash of the worker can duplicate the entry but not skip it. Redis is not durable and can still lose the stream; the outbox row, with `last_error`, is the record. Only a dead-lettered `txn.accepted` event changes a payment (to `FAILED`).

A business rejection, such as insufficient funds, is an outcome and not a failure. The posting rolls back, and a second transaction records `REJECTED` with the error code and closes the event.

The posting worker writes as `system:posting` in the audit log, while the journal entry's actor is the client that asked for the payment: the entry records who moved the money, the log who wrote it.

A database error that reaches a dead letter, `last_error` or the per-event log line is cut down to its primary message and constraint name. PostgreSQL quotes the whole failing row in a constraint error's detail, which SQLAlchemy's `hide_parameters` does not touch. Logs of outages and of 500s keep the full error, server-side.

Ctrl+C is noticed within about a second and can land in the middle of a message. That attempt stays counted, and the message is reclaimed later. This has not been tested on Windows.

### Redelivery guards
All three key on business identifiers, never on stream message ids:
1. `outbox_events.processed_at`;
2. the payment changes state only from `ACCEPTED`;
3. at most one original journal entry per payment: a partial unique index on `journal_entry.transaction_id` (C2).

There is no `processed_event` table. The Phase 1 key `(stream_id, consumer_group)` does not catch a republished message, which gets a new stream id.

## Options considered

### Option A: A Postgres queue only (`SKIP LOCKED` workers read the outbox)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Low: no relay, no second system, no re-drive |
| Correctness risk | Low: one source of truth |
| Operational cost | Low |
| Fan-out, lag | Built by hand |

### Option B: Outbox relayed to Redis Streams (chosen)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Medium: a relay, a re-drive rule and two stores to reason about |
| Correctness risk | Medium; each failure window has a test |
| Operational cost | One more process, and Redis |
| Fan-out, lag | Consumer groups, pending lists and lag are built in |

### Option C: Publish after commit, with no outbox
Rejected. A crash between the commit and the publish loses the event with no trace.

## Trade-off analysis
Option A is simpler and would be correct. Option B was chosen by the repository owner: the event milestone is meant to show consumer groups, redelivery and dead letters against a real broker, and Redis is already in the stack. The price is the relay and the re-drive rule, which exist only because Redis is not the record.

## Consequences
- Easier: a lost or flushed Redis costs a delay, not data. The API keeps accepting while Redis is down.
- Harder: two places show progress. The outbox is the one that counts.
- A second consumer group on one stream would need a processed marker per group, instead of one `processed_at` per event.
- The app role can edit delivery columns, so a compromised app process could mark an event processed. The payment guards still hold. This is the trust boundary [ADR-0003](0003-ledger-enforcement.md) states.
- Replaying a dead letter is a manual admin action. A `FAILED` payment is final: the client submits it again under a new `external_ref`.
- The outbox only grows. One end-to-end run is committed ([benchmark](../../eval/runs/benchmark-b3a5a34.json)); the relay's own latency is not measured.
