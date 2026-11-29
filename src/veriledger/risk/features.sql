-- The Isolation Forest's features, one row for each INR payout asked for, computed only
-- from earlier payouts of the same account. Training and scoring both run this one
-- statement, so they cannot drift apart. The columns after posted_at are the features,
-- in the order model.FEATURES names them.
WITH payout AS (
    SELECT e.id, e.posted_at, l.account_id, l.amount_minor, p.counterparty_ref
      FROM journal_line l
      JOIN journal_entry e ON e.id = l.entry_id AND e.reverses_entry_id IS NULL
      JOIN payment_transaction p ON p.id = e.transaction_id AND p.kind = 'PAYOUT'
     WHERE l.direction = 'DEBIT'
       AND l.currency = 'INR'
       AND e.posted_at <= :until
       AND (CAST(:account_id AS uuid) IS NULL OR l.account_id = CAST(:account_id AS uuid))
       AND NOT EXISTS (SELECT 1 FROM journal_entry r WHERE r.reverses_entry_id = e.id)
),
history AS (
    SELECT id,
           posted_at,
           amount_minor,
           avg(amount_minor) OVER earlier_rows AS earlier_mean,
           stddev_samp(amount_minor) OVER earlier_rows AS earlier_deviation,
           count(*) OVER last_hour AS in_last_hour,
           count(*) OVER last_day AS in_last_day,
           lag(posted_at) OVER by_account AS previous_at,
           row_number() OVER (
               PARTITION BY account_id, counterparty_ref ORDER BY posted_at, id
           ) AS nth_to_counterparty
      FROM payout
    WINDOW by_account AS (PARTITION BY account_id ORDER BY posted_at, id),
           earlier_rows AS (by_account ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),
           last_hour AS (
               PARTITION BY account_id ORDER BY posted_at
               RANGE BETWEEN INTERVAL '1 hour' PRECEDING AND CURRENT ROW EXCLUDE GROUP
           ),
           last_day AS (
               PARTITION BY account_id ORDER BY posted_at
               RANGE BETWEEN INTERVAL '1 day' PRECEDING AND CURRENT ROW EXCLUDE GROUP
           )
),
latest AS (
    SELECT * FROM history
     WHERE posted_at >= :since
       AND (CAST(:entry_id AS uuid) IS NULL OR id = CAST(:entry_id AS uuid))
     ORDER BY posted_at DESC, id DESC
     LIMIT :most
)
SELECT id AS entry_id,
       posted_at,
       ln(CAST(amount_minor AS double precision)) AS log_amount,
       -- No deviation to measure by (fewer than two earlier amounts, or all the same)
       -- gives 0, never a NULL or a division by zero.
       CAST(CASE WHEN earlier_deviation > 0
                 THEN (amount_minor - earlier_mean) / earlier_deviation
                 ELSE 0 END AS double precision) AS amount_z_score,
       sin(2 * pi() * CAST(extract(epoch FROM CAST(posted_at AT TIME ZONE 'UTC' AS time))
           AS double precision) / 86400) AS hour_sin,
       cos(2 * pi() * CAST(extract(epoch FROM CAST(posted_at AT TIME ZONE 'UTC' AS time))
           AS double precision) / 86400) AS hour_cos,
       in_last_hour AS payouts_last_hour,
       in_last_day AS payouts_last_day,
       -- A first payout counts as 30 days after the last one.
       ln(1 + least(coalesce(
           CAST(extract(epoch FROM posted_at - previous_at) AS double precision),
           2592000), 2592000)) AS log_seconds_since_previous,
       CAST(nth_to_counterparty = 1 AS integer) AS new_counterparty
  FROM latest
 ORDER BY posted_at, id
