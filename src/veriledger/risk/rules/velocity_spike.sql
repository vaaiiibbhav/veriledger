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
-- Only these payouts can fall in a candidate's window or history; anything older is
-- before all of them alike, and so changes none of the counts below.
nearby AS (
    SELECT x.*
      FROM subject s
      JOIN payout x
        ON x.posted_at >= s.posted_at - make_interval(secs => CAST(:window_seconds AS integer))
                                      - make_interval(secs => CAST(:history_seconds AS integer))
       AND x.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))
),
-- The payouts whose window holds the subject: those posted from its time up to one
-- window later.
candidate AS (
    SELECT c.*
      FROM subject s
      JOIN nearby c
        ON c.posted_at >= s.posted_at
       AND c.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))
),
-- One pass over time. Each nearby payout is three events: it arrives; it leaves the
-- window of any candidate more than a window after it; it leaves that candidate's
-- history more than a window and a history after it. Each candidate is a probe. At an
-- equal time arrivals come before probes and leavings after, so a payout exactly at a
-- window's start or end, or at its history's start, is counted where it belongs.
event AS (
    SELECT posted_at AS at, 0 AS turn, 1 AS arrived, 0 AS left_window, 0 AS left_history,
           CAST(NULL AS uuid) AS probe
      FROM nearby
    UNION ALL
    SELECT posted_at + make_interval(secs => CAST(:window_seconds AS integer)), 2, 0, 1, 0, NULL
      FROM nearby
    UNION ALL
    SELECT posted_at + make_interval(secs => CAST(:window_seconds AS integer))
                     + make_interval(secs => CAST(:history_seconds AS integer)), 2, 0, 0, 1, NULL
      FROM nearby
    UNION ALL
    SELECT posted_at, 1, 0, 0, 0, id
      FROM candidate
),
-- Running totals from the first event on. Every frame starts at the first row, so it
-- only grows, and nothing is ever read twice: the cost stays in proportion to the
-- events however they fall, and even when they do not fit in memory.
swept AS (
    SELECT probe, at,
           sum(arrived) OVER sweep AS arrived,
           sum(left_window) OVER sweep AS left_window,
           sum(left_history) OVER sweep AS left_history
      FROM event
    WINDOW sweep AS (ORDER BY at, turn ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
),
-- Arrived and not yet left the window: in it. Left the window but not the history: in
-- the history. No history counts as 0, never as NULL.
counted AS (
    SELECT probe AS id,
           at AS window_end,
           arrived - left_window AS window_count,
           left_window - left_history AS history_count
      FROM swept
     WHERE probe IS NOT NULL
)
SELECT c.id AS entry_id,
       CAST(NULL AS uuid) AS related_entry_id,
       jsonb_build_object(
           'debit_account_id', (SELECT account_id FROM subject),
           'window_start', c.window_end - make_interval(secs => CAST(:window_seconds AS integer)),
           'window_end', c.window_end,
           'window_count', c.window_count,
           'history_start', c.window_end - make_interval(secs => CAST(:window_seconds AS integer))
                                         - make_interval(secs => CAST(:history_seconds AS integer)),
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
