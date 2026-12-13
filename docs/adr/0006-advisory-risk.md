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
- Each query takes time in proportion to the payouts it reads. `DUPLICATE_PAYOUT` pairs each payout with the one just before it (`lag`). `VELOCITY_SPIKE` counts with running totals in one pass over time, where each payout arrives, leaves the window and leaves the history. Neither reads a row twice, so neither depends on how many payouts share a window, or on how much fits in memory.
- The velocity baseline is a count over a fixed history divided by the number of windows in it. It is never an average over rows, so an account with no history has a baseline of zero, not a missing one, and the minimum count decides.
- Thresholds are rows in `risk_rule_config`. The app role only reads them. The offline operator CLI changes them with the admin login, and the change is audited. Each flag stores the rule's version and the thresholds that raised it.
- A velocity flag names its window and history by their bounds (version 2). Version 1 also listed up to 100 of the window's entries: in a burst that was most of the evidence, and it was rebuilt for every flag of every evaluation.

### One model
- An Isolation Forest over payouts in INR. One function computes the features for training and for scoring, in one pass over each account's payouts. A feature looks only at the account's payouts in the 30 days before the one it describes. Payouts count as they were posted: a reversal, which can come at any time, changes no feature, so training never sees what scoring could not have.
- The score is the negation of scikit-learn's `score_samples`, so it lies in (0, 1] and higher means more unusual. A payout is flagged when its score is above the 0.99 quantile of the training scores. By construction about 1% of data like the training data is flagged, so a model flag alone means little.
- `random_state` is fixed. The same rows, seed and library versions give the same model.
- The risk worker trains in memory, at start and then hourly, on at most 50,000 payouts from the last 30 days, reading 60 days for their lookback. It returns its connection before fitting. A training that fails is tried again after a minute. With fewer than 256 payouts, the model stays off: no score and no error, and the rules run as usual.
- Nothing is pickled. Loading a pickle can run code, and the model can be refitted from the ledger.
- The handler finds the rule flags and scores the model first, reading only, and then writes every flag together just before the commit, in rule and entry order. So no worker holds a flag uncommitted while the model is slow, and two workers writing the same flags wait for each other instead of deadlocking.
- The model's steps run in savepoints. If one fails, the rule flags still commit and the failure is logged, reduced to its message and constraint: PostgreSQL quotes the whole row in a failure's detail. A failure to train is logged the same way, and the previous model, if any, is kept.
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
- **Scores change after a refit.** So each model flag stores its features, score, threshold, training range, row count, seed and the versions of scikit-learn, NumPy and SciPy, since any of the three can change a score.
- **No backfill.** A payout evaluated while the model is off or failing gets no model score later.
- **Only committed data is seen.** The two-sided search means no pair or spike is missed because of commit order, as long as every event is processed; a dead-lettered event is not, until it is replayed. What is flagged can still differ: while an older payout is uncommitted, a velocity evaluation sees a smaller baseline and can flag what a later one would not, and a duplicate flag can name a different earlier payout than it would once all are committed. Flags are never revised. The model's features have no such guarantee: an earlier payout that commits late is missing from them.
- **A reversal does not remove a flag.** Later evaluations ignore the reversed payout.
- **New accounts are flagged for days, not only on a first burst.** An account's time before its first payout counts as quiet history. With the starting thresholds, an account that steadily makes five or more payouts an hour has c per window against a baseline of c x (its hours of history) / 168, so it is flagged until that history passes 56 hours: about 57 hours after it starts. This follows from the formula; it was not measured. Scaling the baseline to the account's age would change the rule, and needs the owner's decision.
- **A huge payout can be missed.** An Isolation Forest does not extrapolate: every split lies inside the training range, so a value far past it scores like the most extreme value it trained on, no higher. A test shows two amounts a million times apart scoring the same. Neither rule looks at amounts, so nothing in M2 promises to flag one very large payout.
- **Cost grows in proportion to what is read.** A rule evaluation reads every payout the account has made, and computes over those near the entry. Scoring reads the account's payouts of the last 30 days. Training reads every INR payout of the last 60 days into memory. Window frames were tried first: PostgreSQL slides a frame cheaply only while a partition fits in `work_mem`; once it spills, every row re-reads its frame from disk, and a busy account took longer than the 10 second timeout. The tests now run each query with the least memory PostgreSQL allows and a 1.5 second timeout, on data where that would show. Where the linear costs reach the timeout has not been measured.
- **Quality.** The rules and the model are measured only against planted synthetic patterns, built for the rules ([a committed run](../../eval/runs/risk-seed2026-6df65a8.json); the rules alone in [an earlier one](../../eval/runs/risk-rules-seed2026-e4571bb.json)). Decisions on flags arrive with cases in [ADR-0009](0009-cases-and-decisions.md), and are not used to tune anything.
