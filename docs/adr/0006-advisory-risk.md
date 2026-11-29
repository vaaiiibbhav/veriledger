# ADR-0006: Risk flags are advice, from SQL rules and an Isolation Forest

**Status:** Accepted
**Date:** 2026-11-29
**Deciders:** Vaibhav Verma

## Context
After a payment is posted, VeriLedger should point a person at postings worth a look. [ADR-0001](0001-postgres-truth-no-llm-in-core.md) requires the financial core to be correct on its own, so nothing here may decide anything about money. M2 has no settlement data (M3) and no cases or dispositions (M4). All data is synthetic.

## Decision

### Advice only
- A flag is a row in `reconciliation_anomalies`. It never blocks, delays, reverses or rolls back a posting, and never changes a payment's state.
- Risk runs in its own process, `python -m veriledger.risk`, which consumes `vl:risk.evaluate` after the posting has committed. `ledger/`, `intake/`, `events/` and the posting worker never import `risk/`, and only `risk/` imports scikit-learn.
- A failing rule fails its risk event: it is retried, then dead-lettered. No payment changes.
- Flags are append-only. Triggers audit them, and the app role can only insert and read them.
- A flag is unique for each rule and entry, and an entry has at most one model flag. Inserts use `ON CONFLICT DO NOTHING`, so at-least-once delivery cannot create a second flag.

### Two rules
`DUPLICATE_PAYOUT` and `VELOCITY_SPIKE`, each one SQL file with bound parameters, over payouts that have not been reversed.
- No rule reads the clock. Every window is anchored on a ledger `posted_at`.
- Events arrive in any order, and `posted_at` is when a transaction started, not when it committed. So each evaluation also looks forward: it checks every pair or window that holds the entry.
- The velocity baseline is a count over a fixed history divided by the number of windows in it. It is never an average over rows, so an account with no history has a baseline of zero, not a missing one, and the minimum count decides.
- Thresholds are rows in `risk_rule_config`. The app role only reads them. The offline operator CLI changes them with the admin login, and the change is audited. Each flag stores the rule's version and the thresholds that raised it.

### One model
- An Isolation Forest over payouts in INR. One SQL query builds the features for training and for scoring, from earlier payouts only.
- The score is the negation of scikit-learn's `score_samples`, so it lies in (0, 1] and higher means more unusual. A payout is flagged when its score is above the 0.99 quantile of the training scores. By construction about 1% of data like the training data is flagged, so a model flag alone means little.
- `random_state` is fixed. The same rows, seed and library versions give the same model.
- The risk worker trains in memory, at start and then hourly, on at most 50,000 payouts from the last 30 days. A training that fails is tried again after a minute. With fewer than 256 payouts, the model stays off: no score and no error, and the rules run as usual.
- Nothing is pickled. Loading a pickle can run code, and the model can be refitted from the ledger.
- Scoring runs in a savepoint. If it fails, the rule flags still commit and the failure is logged. A failure to train is logged too, and the previous model, if any, is kept.
- A score and a rule never share a row: a rule flag has a code and no score, a model flag a score and no code. A database constraint enforces it.

## Options considered

| Option | Assessment |
|---|---|
| Score inside the posting transaction | Rejected: a slow or broken scorer could delay or undo a posting |
| A batch job on a schedule | Rejected for now: the events already exist, and a second trigger path would need its own bookkeeping |
| Save the fitted model to disk | Rejected: a pickle is executable content, and a saved model needs versioning and storage that M2 has no use for |
| A separate database role for risk | Not in M2. It would turn "risk cannot touch money" from a property of the code into a database boundary |

## Consequences
- **Not a database boundary.** The risk worker uses the same app role as posting. A test shows that the handler writes only flags and their audit rows, but the role could do more.
- **Scores change after a refit.** So each model flag stores its features, score, threshold, training range, row count, seed and library versions.
- **No backfill.** A payout evaluated while the model is off or failing gets no model score later.
- **Only committed data is seen.** The two-sided search makes the rules independent of commit order, as long as every event is processed. A dead-lettered event is not, until it is replayed. The model's features have no such guarantee: an earlier payout that commits late is missing from them.
- **A reversal does not remove a flag.** Later evaluations ignore the reversed payout.
- **First bursts are flagged.** A new account has no baseline, so a legitimate first burst is a false positive.
- **A huge payout can be missed.** An Isolation Forest does not extrapolate: every split lies inside the training range, so a value far past it scores like the most extreme value it trained on, no higher. A test shows two amounts a million times apart scoring the same. Accounts' first payouts, with no history and new counterparties, can also score highest and set the threshold: seen while building, a payout thousands of times an account's usual amount, to a new counterparty, was not flagged. Neither rule looks at amounts, so nothing in M2 promises to flag one very large payout.
- **Cost grows with history.** Each rule evaluation reads all of the account's payouts. A velocity evaluation counts only the windows that hold the payout: without `MATERIALIZED` on those candidates, PostgreSQL counted a window for every payout the account had ever made, and a test now holds the count to the candidates. A long enough history would still reach the 10 second statement timeout and dead-letter that account's risk events. How long has not been measured.
- **Quality.** The rules are measured only against planted synthetic patterns ([a committed run](../../eval/runs/risk-rules-seed2026-8898a0d.json)). The model's quality is not measured until M4.
