-- DUPLICATE_PAYOUT: two payouts from one account, to one counterparty, for the same
-- amount in the same currency, within the window. The later one by (posted_at, id) is
-- flagged, against the one just before it.
--
-- The search runs forwards as well as back. posted_at is when a transaction started,
-- not when it committed, so an earlier payout can appear after a later one has been
-- asked about.
WITH debited AS (
    SELECT account_id FROM journal_line
     WHERE entry_id = CAST(:entry_id AS uuid) AND direction = 'DEBIT'
),
-- The live payouts out of the same account: no reversals, and nothing since reversed.
payout AS (
    SELECT e.id, e.posted_at, l.account_id, l.currency, l.amount_minor, p.counterparty_ref
      FROM debited d
      JOIN journal_line l ON l.account_id = d.account_id AND l.direction = 'DEBIT'
      JOIN journal_entry e ON e.id = l.entry_id AND e.reverses_entry_id IS NULL
      JOIN payment_transaction p ON p.id = e.transaction_id AND p.kind = 'PAYOUT'
     WHERE NOT EXISTS (SELECT 1 FROM journal_entry r WHERE r.reverses_entry_id = e.id)
),
subject AS (
    SELECT * FROM payout WHERE id = CAST(:entry_id AS uuid)
),
-- The payouts like the subject from one window before it to one window after: every
-- payout the subject can be the twin of, and every twin each of those can have.
alike AS (
    SELECT x.*
      FROM subject s
      JOIN payout x
        ON x.counterparty_ref = s.counterparty_ref
       AND x.currency = s.currency
       AND x.amount_minor = s.amount_minor
       AND x.posted_at >= s.posted_at - make_interval(secs => CAST(:window_seconds AS integer))
       AND x.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))
),
-- Each with the payout just before it. lag reads one row back, so the cost stays in
-- proportion to the payouts, however many share a window.
paired AS (
    SELECT a.*,
           lag(a.id) OVER by_time AS earlier_id,
           lag(a.posted_at) OVER by_time AS earlier_at
      FROM alike a
    WINDOW by_time AS (ORDER BY a.posted_at, a.id)
)
SELECT c.id AS entry_id,
       c.earlier_id AS related_entry_id,
       jsonb_build_object(
           'debit_account_id', c.account_id,
           'counterparty_ref', c.counterparty_ref,
           'currency', c.currency,
           'amount_minor', c.amount_minor,
           'posted_at', c.posted_at,
           'related_posted_at', c.earlier_at,
           'seconds_apart', extract(epoch FROM c.posted_at - c.earlier_at)
       ) AS evidence
  FROM subject s
  -- The payouts the subject can be the twin of: itself, and those up to a window later.
  JOIN paired c
    ON c.posted_at >= s.posted_at
   AND c.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))
 WHERE c.earlier_at >= c.posted_at - make_interval(secs => CAST(:window_seconds AS integer))
