-- VELOCITY_SPIKE: a window holds c payouts from one account, with c >= min_count and
-- c > multiplier * b, where b is the mean number per window over the history before it.
-- The payout that ends the window is flagged. Both ends of the window are inside it, and
-- the history runs from its start, included, to the start of the window, excluded.
--
-- Every window that holds the subject is checked, not only the one that ends with it.
-- posted_at is when a transaction started, not when it committed, so the evaluation
-- that sees a window complete may belong to any payout in it.
WITH debited AS (
    SELECT account_id FROM journal_line
     WHERE entry_id = CAST(:entry_id AS uuid) AND direction = 'DEBIT'
),
-- The live payouts out of the same account: no reversals, and nothing since reversed.
payout AS (
    SELECT e.id, e.posted_at, l.account_id
      FROM debited d
      JOIN journal_line l ON l.account_id = d.account_id AND l.direction = 'DEBIT'
      JOIN journal_entry e ON e.id = l.entry_id AND e.reverses_entry_id IS NULL
      JOIN payment_transaction p ON p.id = e.transaction_id AND p.kind = 'PAYOUT'
     WHERE NOT EXISTS (SELECT 1 FROM journal_entry r WHERE r.reverses_entry_id = e.id)
),
subject AS (
    SELECT * FROM payout WHERE id = CAST(:entry_id AS uuid)
),
-- The payouts whose window holds the subject: those posted from its time up to one
-- window later. MATERIALIZED, or PostgreSQL moves the count condition below this join
-- and counts a window for every payout the account has ever made.
candidate AS MATERIALIZED (
    SELECT c.*
      FROM subject s
      JOIN payout c
        ON c.posted_at >= s.posted_at
       AND c.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))
),
bounds AS (
    SELECT id,
           account_id,
           posted_at AS window_end,
           posted_at - make_interval(secs => CAST(:window_seconds AS integer)) AS window_start,
           posted_at - make_interval(secs => CAST(:window_seconds AS integer))
                     - make_interval(secs => CAST(:history_seconds AS integer)) AS history_start
      FROM candidate
),
-- count(*) over an empty history is 0, where an average would be NULL and no comparison
-- with it would ever be true. Each candidate is counted afresh, so one evaluation costs
-- candidates times the account's payouts: a window function would make it linear if
-- that ever shows.
counted AS (
    SELECT b.*,
           (SELECT count(*) FROM payout x
             WHERE x.posted_at >= b.window_start AND x.posted_at <= b.window_end
           ) AS window_count,
           (SELECT count(*) FROM payout x
             WHERE x.posted_at >= b.history_start AND x.posted_at < b.window_start
           ) AS history_count
      FROM bounds b
)
SELECT c.id AS entry_id,
       CAST(NULL AS uuid) AS related_entry_id,
       jsonb_build_object(
           'debit_account_id', c.account_id,
           'window_start', c.window_start,
           'window_end', c.window_end,
           'window_count', c.window_count,
           -- The latest 100 at most, so a very long burst cannot make evidence huge.
           'window_entry_ids', (
               SELECT jsonb_agg(latest.id)
                 FROM (SELECT x.id FROM payout x
                        WHERE x.posted_at >= c.window_start AND x.posted_at <= c.window_end
                        ORDER BY x.posted_at DESC, x.id DESC
                        LIMIT 100) AS latest
           ),
           'history_start', c.history_start,
           'history_count', c.history_count,
           'baseline_per_window', round(
               c.history_count * CAST(:window_seconds AS numeric)
               / CAST(:history_seconds AS numeric), 4)
       ) AS evidence
  FROM counted c
 WHERE c.window_count >= CAST(:min_count AS integer)
   -- c > multiplier * b, with b = history_count * window / history, cross-multiplied so
   -- that the comparison divides and rounds nothing.
   AND c.window_count * CAST(:history_seconds AS numeric)
       > CAST(:multiplier AS numeric) * c.history_count * CAST(:window_seconds AS numeric)
 ORDER BY c.id
