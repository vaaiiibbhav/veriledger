# ADR-0008: Settlement files are matched to payments in SQL, and every line ends somewhere

**Status:** Accepted
**Date:** 2026-12-13
**Deciders:** Vaibhav Verma

## Context
Until M3, a posted payment stopped at `AWAITING_SETTLEMENT`. Nothing confirmed that money really reached or left the bank. In the domain chosen in [ADR-0001](0001-postgres-truth-no-llm-in-core.md) (UPI-style collections and payouts), the bank says what moved in a settlement file: one file for each account and value date, with one line for each movement. Reconciliation matches those lines to payments and posts what the bank charged. It also records everything that does not agree. The file comes from outside, so it is untrusted input. All data is synthetic.

## Decision

### Which payments settle
- An account can be marked `settles_externally` when it is opened, and only an `ASSET` account can be. It stands for a balance held at a bank or a payment provider. Accounts never change, so a payment's need to settle is fixed when it is posted.
- Posting moves a payment that touches such an account to `AWAITING_SETTLEMENT`. Its direction is `IN` when that account is debited (money arrives at the bank) and `OUT` when it is credited. A payment between two internal accounts has nothing outside to confirm it, so posting moves it straight to `SETTLED`.
- `AWAITING_SETTLEMENT` moves only to `SETTLED` or `MISMATCHED`. `MISMATCHED` is final until cases arrive in M4.
- `settlement_terms` holds, for each external account, the fee account (an `EXPENSE` account in its currency), the fee tolerance in minor units, and `settle_within_days`. The app role only reads it. The operator CLI writes it with the admin login, as it does risk thresholds (ADR-0005), and every change is audited.

### Files come in by command
- `python -m veriledger.reconciliation import` reads a file from disk and runs as the app role. A bank delivers these files itself (over SFTP, say); API clients do not send them. So there is no new HTTP write path, the API keeps its 16 KiB body limit, and ADR-0005's coarse authorisation does not reach settlement.
- The file is CSV, read with the standard library. It has a fixed header and these columns:
  - the bank's line reference;
  - our reference (the payment id, optional);
  - `CR` or `DR`;
  - the amount in decimal units with at most two places, converted with `Decimal` and never `float`;
  - the currency, which must be the account's.

  The account, the bank's batch reference and the value date are arguments.
- The whole file is checked before anything is stored: header, encoding, sizes, amounts, and repeated line references. Errors give the line and column, never the content. A file that fails stores nothing.
- A batch is unique per account and batch reference. Importing the same file again does nothing. The same reference with different content (by SHA-256) is refused.
- **Batches of one account arrive in value-date order.** An earlier date than one already imported is refused, so a payment is never called missing before a late file could have cleared it.

### What the database guarantees
- Batches, lines, matches, exceptions and runs are append-only and audited. The app role may read and insert them, and nothing else.
- A batch is sealed: lines can be added only by the transaction that created it, and at commit their count and net total must equal what the batch says.
- **A line is matched at most once and a payment is settled at most once** (I6): unique indexes on the match's line and on its payment.
- A match agrees with its payment, checked at commit. Both name the same external account, currency and direction. The amounts differ by exactly the match's fee, which is within the account's tolerance and costs us (we received less, or the bank took more). A fee above zero is a separate journal entry that moves exactly that fee from the fee account to the external account.
- A payment's state agrees with its settlement, checked at commit and queued from every table whose new rows could break it:
  - `SETTLED` means it has one match, or that it touches no external account;
  - `MISMATCHED` means it has an `AMOUNT_MISMATCH` exception and no match;
  - `AWAITING_SETTLEMENT` means neither.
- An exception names a line, a payment or both, as its kind requires (a CHECK). It is unique per kind and line, and per kind and payment where one per payment is meant.
- **Every line ends somewhere.** A run finishes by inserting its `reconciliation_run` row. At that commit, every line of the batch has a match or exactly one exception that ends a line (`MISSING_INTERNALLY`, `AMBIGUOUS_MATCH`, `AMOUNT_MISMATCH` or `DUPLICATE_SETTLEMENT`), never both and never neither. A batch is reconciled at most once.

### Matching
One run per batch, in one READ COMMITTED transaction of set-based SQL. Candidates are payments on the batch's account in `AWAITING_SETTLEMENT` whose entry has not been reversed. A payment's date is its entry's `posted_at` in India time, the calendar a bank there uses for value dates. The steps run in this order:

1. **Exact:** our reference names a candidate with the same amount, currency and direction.
2. **Fee:** our reference names a candidate and only the amount differs. If the difference costs us and is within tolerance, the line matches and the fee is posted through `post_entry_in` (client `system:reconciliation`, idempotency key `fee:<line id>`). Otherwise the result is `AMOUNT_MISMATCH` and the payment becomes `MISMATCHED`. When several lines name one payment, the lowest line number decides.
3. **Duplicates:** a remaining line whose reference names a payment of this account that is already settled or mismatched, now or earlier, is `DUPLICATE_SETTLEMENT`.
4. **Unreferenced:** for a remaining line, with no reference or one that names nothing usable, candidates are those with the same amount, currency and direction, posted within a day of the value date. The pair matches only when the line has exactly one candidate and the candidate exactly one line. Several candidates are `AMBIGUOUS_MATCH`, listed in the evidence, never a guess. None is `MISSING_INTERNALLY`.
5. **Late:** a match whose value date is more than `settle_within_days` after its payment's date also gets `LATE_SETTLEMENT`. The match stands.
6. **Missing:** a candidate still unmatched whose date is more than `settle_within_days` before the value date gets `MISSING_IN_SETTLEMENT`, once.

The M2 plan had a risk rule, `SETTLEMENT_DRIFT`, for "posted but not settled in time". That is step 6. Kept as one exception, the question has one answer, not a flag and an exception that could disagree.

No step reads the clock. Every window is anchored on the batch's value date, as the risk rules are anchored on `posted_at`.

### Delivery and concurrency
- Importing a batch queues `settlement.received` through the outbox (ADR-0004). A new group, `cg:recon`, in a new process, `python -m veriledger.reconciliation worker`, runs the match with the M2 consumer: retries, the dead-letter stream, commit before `XACK`.
- A run, and an import, first lock the account's `settlement_terms` row, so the work for one bank account goes one at a time. The unique indexes and the run row are a second guard that holds without the lock.
- A run waits while a payment on the account, created on or before the value date, is still `ACCEPTED`. It raises a retryable error, so posting a few seconds behind never turns a line into `MISSING_INTERNALLY`. A payment stuck there makes the run dead-letter, where an operator sees it.

## Options considered

| Option | Assessment |
|---|---|
| Upload files over `POST /v1/settlements/batches` | Rejected: a bank is not an API client, it needs a second body limit, and any write key could add a settlement |
| Match one line at a time on a stream per line | Rejected: tier 4 needs to see the whole batch to refuse ambiguous pairs, and set-based SQL states each rule once |
| `SETTLEMENT_DRIFT` as a third risk rule | Rejected: it repeats `MISSING_IN_SETTLEMENT`, and would need a second event from each run |
| Absorb a small difference into the payment | Rejected: the ledger would no longer equal the bank. The fee is an entry of its own |
| Match amount-only lines on the closest candidate | Rejected: a guess that is wrong moves money silently. Ambiguity is an exception |

## Consequences
- **The ledger agrees with the bank for what matched.** For each batch, the external account's movement from its matched payments and their fees equals the file's net total for those lines. A property test checks this.
- **No partial settlement.** One payment cannot settle across several lines, and bank returns and chargebacks are not modelled.
- **Two-decimal currencies only,** one currency per settlement account.
- **Reversed payments are not matched.** A line naming one is treated as having no usable reference.
- **A run checks once, at its start, for payments still waiting to post.** A payment accepted while a run is under way is not waited for, so a line naming it becomes `MISSING_INTERNALLY`. A bank cannot settle a payment before it is sent, so only a file imported ahead of its own payments meets this.
- **`MISMATCHED` and exceptions are not resolved in M3.** That needs a person's recorded decision, which comes with M4's cases ([ADR-0009](0009-cases-and-decisions.md)).
- **Fee entries reach the risk worker** like any entry. The rules read only payouts, so each costs one evaluation that flags nothing.
- **Size.** A run is one transaction under the app role's 10 s statement timeout. The committed evaluation records the time for 10,000 lines. Every line is also audited, and that cost is part of the same time.
