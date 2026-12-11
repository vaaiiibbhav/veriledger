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
-- The payouts that this one can make into a repeat: itself, and any like it that was
-- posted up to one window later.
candidate AS (
    SELECT c.*
      FROM subject s
      JOIN payout c
        ON c.counterparty_ref = s.counterparty_ref
       AND c.currency = s.currency
       AND c.amount_minor = s.amount_minor
       AND c.posted_at >= s.posted_at
       AND c.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))
)
SELECT c.id AS entry_id,
       earlier.id AS related_entry_id,
       jsonb_build_object(
           'debit_account_id', c.account_id,
           'counterparty_ref', c.counterparty_ref,
           'currency', c.currency,
           'amount_minor', c.amount_minor,
           'posted_at', c.posted_at,
           'related_posted_at', earlier.posted_at,
           'seconds_apart', extract(epoch FROM c.posted_at - earlier.posted_at)
       ) AS evidence
  FROM candidate c
 CROSS JOIN LATERAL (
    SELECT x.id, x.posted_at
      FROM payout x
     WHERE x.counterparty_ref = c.counterparty_ref
       AND x.currency = c.currency
       AND x.amount_minor = c.amount_minor
       AND (x.posted_at, x.id) < (c.posted_at, c.id)
       AND x.posted_at >= c.posted_at - make_interval(secs => CAST(:window_seconds AS integer))
     ORDER BY x.posted_at DESC, x.id DESC
     LIMIT 1
 ) AS earlier
 ORDER BY c.id
