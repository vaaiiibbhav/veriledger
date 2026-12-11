"""Plants backdated payout history, for the rule tests and the rule evaluation.

The ledger refuses a backdated entry, even from the admin role. So this switches every
trigger off for one transaction (`session_replication_role = replica`, which only a
superuser can set). Foreign keys go off with them: an entry with no lines, or a line
pointing at nothing, would be accepted. So it touches only the test database, and
before committing it checks every row the transaction wrote or changed, and every entry
and payment those rows belong to. Nothing else may open a way around the triggers.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

TEST_DATABASE = "veriledger_test"
SEEDER = "history-seeder"


@dataclass(frozen=True)
class Payout:
    """A payment that was posted at `posted_at`. Its kind may be other than PAYOUT."""

    debit_account: UUID
    credit_account: UUID
    posted_at: datetime
    amount_minor: int = 10_000
    counterparty: str = "cp-1"
    currency: str = "INR"
    kind: str = "PAYOUT"


# Each takes one array per column, so any number of payouts costs three statements.
INSERT_PAYMENTS = text(
    "INSERT INTO payment_transaction (id, client_id, external_ref, kind, debit_account_id, "
    "credit_account_id, currency, amount_minor, counterparty_ref, description, actor, state, "
    "created_at) "
    "SELECT p.id, :seeder, 'seed-' || p.id, CAST(p.kind AS payment_kind), p.debit, p.credit, "
    "p.currency, p.amount, p.counterparty, 'seeded history', :seeder, 'AWAITING_SETTLEMENT', "
    "p.posted_at "
    "FROM unnest(CAST(:payments AS uuid[]), CAST(:kinds AS text[]), CAST(:debits AS uuid[]), "
    "CAST(:credits AS uuid[]), CAST(:currencies AS text[]), CAST(:amounts AS bigint[]), "
    "CAST(:counterparties AS text[]), CAST(:posted AS timestamptz[])) "
    "AS p(id, kind, debit, credit, currency, amount, counterparty, posted_at)"
)
INSERT_ENTRIES = text(
    "INSERT INTO journal_entry (id, description, actor, posted_at, transaction_id) "
    "SELECT e.id, 'seeded history', :seeder, e.posted_at, e.payment "
    "FROM unnest(CAST(:entries AS uuid[]), CAST(:posted AS timestamptz[]), "
    "CAST(:payments AS uuid[])) AS e(id, posted_at, payment)"
)
INSERT_LINES = text(
    "INSERT INTO journal_line (entry_id, account_id, currency, direction, amount_minor) "
    "SELECT e.id, side.account, e.currency, side.direction, e.amount "
    "FROM unnest(CAST(:entries AS uuid[]), CAST(:debits AS uuid[]), CAST(:credits AS uuid[]), "
    "CAST(:currencies AS text[]), CAST(:amounts AS bigint[])) "
    "AS e(id, debit, credit, currency, amount) "
    "CROSS JOIN LATERAL (VALUES (e.debit, CAST('DEBIT' AS line_direction)), "
    "(e.credit, CAST('CREDIT' AS line_direction))) AS side(account, direction)"
)
INSERT_REVERSAL = text(
    "INSERT INTO journal_entry (id, description, actor, posted_at, reverses_entry_id, "
    "transaction_id) SELECT :id, 'seeded reversal', :seeder, :posted_at, id, transaction_id "
    "FROM journal_entry WHERE id = :original"
)
MIRROR_LINES = text(
    "INSERT INTO journal_line (entry_id, account_id, currency, direction, amount_minor) "
    "SELECT :id, account_id, currency, "
    "CAST(CASE direction WHEN 'DEBIT' THEN 'CREDIT' ELSE 'DEBIT' END AS line_direction), "
    "amount_minor FROM journal_line WHERE entry_id = :original"
)

# What the ledger's own checks and foreign keys would have refused, among the rows this
# transaction wrote or changed: a row's xmin names the transaction that wrote its current
# version. Entries that gained or changed a line are checked as a whole, old ones too.
PROBLEMS = text(
    """
    WITH new_line AS (
        SELECT * FROM journal_line WHERE xmin = pg_current_xact_id()::xid
    ), touched AS (
        SELECT id, reverses_entry_id FROM journal_entry
         WHERE xmin = pg_current_xact_id()::xid
        UNION
        SELECT e.id, e.reverses_entry_id
          FROM journal_entry e JOIN new_line l ON l.entry_id = e.id
    ), new_payment AS (
        SELECT * FROM payment_transaction WHERE xmin = pg_current_xact_id()::xid
    )
    SELECT 'a line belongs to no entry' FROM new_line l
     WHERE NOT EXISTS (SELECT 1 FROM journal_entry e WHERE e.id = l.entry_id)
    UNION
    SELECT 'an entry has fewer than two lines' FROM touched e
     WHERE (SELECT count(*) FROM journal_line l WHERE l.entry_id = e.id) < 2
    UNION
    SELECT 'an entry does not balance'
      FROM journal_line l JOIN touched e ON e.id = l.entry_id
     GROUP BY l.entry_id, l.currency
    HAVING sum(CASE l.direction WHEN 'DEBIT' THEN l.amount_minor ELSE -l.amount_minor END) <> 0
    UNION
    SELECT 'a line names a missing account, or one in another currency' FROM new_line l
     WHERE NOT EXISTS (
        SELECT 1 FROM account a WHERE a.id = l.account_id AND a.currency = l.currency)
    UNION
    SELECT 'a payment names a missing account, or one in another currency' FROM new_payment p
     WHERE NOT EXISTS (SELECT 1 FROM account a
                        WHERE a.id = p.debit_account_id AND a.currency = p.currency)
        OR NOT EXISTS (SELECT 1 FROM account a
                        WHERE a.id = p.credit_account_id AND a.currency = p.currency)
    UNION
    SELECT 'an entry reverses a missing entry' FROM touched e
     WHERE e.reverses_entry_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM journal_entry o WHERE o.id = e.reverses_entry_id)
    """
)
# The ledger's own rule that a payment and its entries agree, run by hand for every
# payment this transaction wrote or changed, or whose entries it touched.
AGREEMENT = text(
    """
    SELECT payment_check_agreement(id) FROM (
        SELECT id FROM payment_transaction WHERE xmin = pg_current_xact_id()::xid
        UNION
        SELECT e.transaction_id FROM journal_entry e
         WHERE e.transaction_id IS NOT NULL
           AND (e.xmin = pg_current_xact_id()::xid
                OR EXISTS (SELECT 1 FROM journal_line l
                            WHERE l.entry_id = e.id AND l.xmin = pg_current_xact_id()::xid))
    ) AS checked
    """
)


@contextmanager
def seeding(admin_engine: Engine) -> Iterator[Connection]:
    """One transaction with the triggers off. It commits only if what was written in it
    holds up."""
    with admin_engine.begin() as conn:
        database = conn.execute(text("SELECT current_database()")).scalar_one()
        if database != TEST_DATABASE:
            raise RuntimeError(f"the history seeder only seeds {TEST_DATABASE}, not {database}")
        conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
        yield conn
        _verify(conn)


@contextmanager
def rolled_back(admin_engine: Engine) -> Iterator[Connection]:
    """Like seeding(), but everything is rolled back at the end, so nothing needs
    checking: for a test that needs a lot of history only while it looks at it.

    Rolled-back rows still take space until a vacuum, and every later scan reads past
    them, so this vacuums at the end, as autovacuum eventually would."""
    with admin_engine.connect() as conn:
        transaction = conn.begin()
        try:
            database = conn.execute(text("SELECT current_database()")).scalar_one()
            if database != TEST_DATABASE:
                raise RuntimeError(f"the history seeder only seeds {TEST_DATABASE}, not {database}")
            conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
            yield conn
        finally:
            transaction.rollback()
        # VACUUM cannot run inside a transaction.
        conn.execution_options(isolation_level="AUTOCOMMIT").exec_driver_sql(
            "VACUUM journal_entry, journal_line, payment_transaction"
        )


def _verify(conn: Connection) -> None:
    problems = sorted(conn.execute(PROBLEMS).scalars())
    if problems:
        raise RuntimeError(f"seeded history is not valid: {'; '.join(problems)}")
    try:
        conn.execute(AGREEMENT)
    except IntegrityError as error:
        raise RuntimeError(f"seeded history is not valid: {error.orig}") from error


def plant(conn: Connection, payouts: Sequence[Payout]) -> list[UUID]:
    """Write each payment, its entry and its two lines. Returns the entry ids in order."""
    if not payouts:
        return []
    entries = [uuid4() for _ in payouts]
    columns = {
        "seeder": SEEDER,
        "payments": [uuid4() for _ in payouts],
        "entries": entries,
        "kinds": [p.kind for p in payouts],
        "debits": [p.debit_account for p in payouts],
        "credits": [p.credit_account for p in payouts],
        "currencies": [p.currency for p in payouts],
        "amounts": [p.amount_minor for p in payouts],
        "counterparties": [p.counterparty for p in payouts],
        "posted": [p.posted_at for p in payouts],
    }
    for statement in (INSERT_PAYMENTS, INSERT_ENTRIES, INSERT_LINES):
        conn.execute(statement, columns)
    return entries


def reverse(conn: Connection, entry_id: UUID, posted_at: datetime) -> UUID:
    reversal = uuid4()
    row = {"id": reversal, "seeder": SEEDER, "posted_at": posted_at, "original": entry_id}
    conn.execute(INSERT_REVERSAL, row)
    conn.execute(MIRROR_LINES, {"id": reversal, "original": entry_id})
    return reversal


def seed(admin_engine: Engine, payouts: Sequence[Payout]) -> list[UUID]:
    with seeding(admin_engine) as conn:
        return plant(conn, payouts)
