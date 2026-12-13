# ADR-0009: A person decides every flag and exception, and a second person approves what moves money

**Status:** Accepted
**Date:** 2026-12-13
**Deciders:** Vaibhav Verma

## Context
Risk flags ([ADR-0006](0006-advisory-risk.md)) and settlement exceptions ([ADR-0008](0008-settlement-and-reconciliation.md)) are raised and then left alone. Nobody says whether a flag was right. A `MISMATCHED` payment stays so. And a bank line that names no payment leaves the ledger's bank account different from the bank's. [ADR-0001](0001-postgres-truth-no-llm-in-core.md) says a person decides and the code carries the decision out, so M4 records a person's decision and does what it says, under the same database checks as every other write. All data is synthetic.

## Decision

### Cases
- `review_case` has one row for each risk flag and each reconciliation exception. Its subject is exactly one of `anomaly_id` and `exception_id` (a CHECK), and each is unique.
- `AFTER INSERT` triggers on `reconciliation_anomalies` and `reconciliation_exception` open the case in the same transaction. A flag or exception written by any SQL, including SQL that bypasses the services, has its case.
- A case's status is derived, never stored. The view `review_case_status` says it is closed when it has a final decision. A `MISSING_IN_SETTLEMENT` case also closes when its payment is later settled by a file. The status can then never disagree with what happened, as a balance never disagrees with its lines.

### Outcomes

| Case | Outcome | What it does |
|---|---|---|
| Risk flag | `FALSE_POSITIVE`, `CONFIRMED` | Labels the flag. Moves no money: a flag stays advice |
| `LATE_SETTLEMENT` | `ACKNOWLEDGED` | Nothing more: the match already stands |
| `AMOUNT_MISMATCH` | `MATCH_PAYMENT`, naming the line's own payment | Settles the payment with a `MANUAL` match, and posts the difference |
| `AMBIGUOUS_MATCH` | `MATCH_PAYMENT`, naming one of the listed candidates | The same |
| `MISSING_INTERNALLY` | `MATCH_PAYMENT`, naming a payment of the account in the line's direction | The same |
| `AMBIGUOUS_MATCH`, `MISSING_INTERNALLY`, `DUPLICATE_SETTLEMENT` | `WRITE_OFF` | Posts the line's whole amount between the bank account and the differences account, so the ledger follows the bank |
| `MISSING_IN_SETTLEMENT` | `REVERSE_PAYMENT` | Reverses the payment's entry; the payment becomes `RETURNED` |

A payment that a decision names must still be open: waiting for settlement (or `MISMATCHED`, for its own mismatch), and not reversed. All of an ambiguous line's candidates may have settled elsewhere by the time a person looks, so `WRITE_OFF` is allowed there too.

- **The difference** is what the bank moved minus what the payment moved, on the bank account. It is posted between the bank account and the account's differences account, named in its settlement terms (`difference_account_id`, an internal `EXPENSE` account). Fees stay in the fee account. A difference can be in our favour, so the differences account must be allowed to go negative. Terms without one take no approval that would post a difference.
- A money-moving outcome posts through `post_entry_in`, as client `system:cases`, with idempotency key `case:<case id>`, inside the approval's transaction.

### Two people for money
- `case_decision` records the outcome, the payment it names (for `MATCH_PAYMENT`), a reason, the deciding client and an idempotency key. A label or `ACKNOWLEDGED` is final at once. A money-moving outcome is a proposal.
- `case_approval` records `APPROVED` or `REJECTED`, a reason, the approving client and, when approved, the entry posted. The money moves only at an approval, by a client other than the proposer's. A rejected proposal leaves the case open for another.
- An approval and a reconciliation run on the same bank account take the account's settlement lock (ADR-0008), so they take turns. A file that settles a payment first makes a later approval naming it fail, and the case stays open.

### What the database guarantees
- One case per flag and per exception.
- An outcome is one its case's kind allows, and names a payment exactly when it is `MATCH_PAYMENT`.
- A case has at most one final decision: a label, or a proposal whose approval says `APPROVED`. Partial unique indexes enforce it, on the decision for labels and on the approval, which copies the case id, for approvals.
- A case has at most one open proposal, meaning one with no approval yet. An index cannot see a missing row, so a trigger checks this while holding a lock on the case.
- An approval is by a client other than the proposer's, and a proposal has at most one approval.
- An approved outcome has exactly its effect, checked at commit:
  - `MATCH_PAYMENT`: one `MANUAL` match of the line and payment, and an entry moving exactly the difference (none when it is zero). The payment is `SETTLED`.
  - `WRITE_OFF`: an entry moving exactly the line's amount, in its direction.
  - `REVERSE_PAYMENT`: the reversal of the payment's original entry. The payment is `RETURNED`.
- ADR-0008's rules widen only as far as an approved decision needs:
  - a line with an exception that ends it may also have a `MANUAL` match;
  - `MISMATCHED` may become `SETTLED`, and `AWAITING_SETTLEMENT` may become `RETURNED`;
  - a `MANUAL` match need not agree on amount, because its approval's entry carries the difference.

  In each case the database requires the approved decision.
- Decisions and approvals are append-only and audited. The app role may read them and insert them, and nothing else.

### API
- Scopes `cases:read` and `cases:write`.
- `GET /v1/cases` and `GET /v1/cases/{id}`.
- `POST /v1/cases/{id}/decisions`, and `POST /v1/decisions/{id}/approval`.
- Writes take an `Idempotency-Key`, as payments do. A decided case or an open proposal is a `409`, and approving your own proposal is a `403`.
- Authorisation stays coarse (ADR-0005): any `cases:write` key may decide or approve any case. The public site does not expose `/v1` (ADR-0007).

## Options considered

| Option | Assessment |
|---|---|
| One person decides alone | Rejected: any single write key could write money off. The second person costs a table and an endpoint |
| A stored case status | Rejected: it can disagree with the decisions and settlements it summarises |
| One case per payment | Rejected: a decision would cover subjects with different rules, and its checks would stop being exact |
| Absorb a difference into the fee | Rejected: a fee is a bank charge within tolerance. A difference is a person's write-off, and the books keep the two apart |
| Edit the exception or flag to resolve it | Rejected: both are append-only evidence. A decision is a new row beside them |

## Consequences
- **A client id stands for a person.** Two keys of one client count as one person for the second-person rule. That suits synthetic data; real use would need an identity per person.
- **The database checks names, not people.** It compares the client named on the proposal with the one named on the approval. That those names belong to the callers is the API's job: it takes them from the authenticated key, never from the request body.
- **A decided case is final.** Correcting a wrong decision would mean reversing its entries and reopening the case, which M4 does not do.
- **Nothing decides on the demo,** so its cases accumulate. The model alone flags about 1% of payouts by construction.
- **Downgrading past M4 loses decisions,** and only with the `allow_data_loss` flag. Payments a person settled or returned go back to what the bank's file left them as, which M3's checks accept. The entries those approvals posted stay, as every posting does.
- **A line naming a `RETURNED` payment** is treated as naming nothing usable, so it is matched by amount and date or raised as `MISSING_INTERNALLY`, and a person decides it.
- **The labels are not used to tune anything.** The comparison of rules and the model uses the planted labels of a synthetic run, not decisions.
