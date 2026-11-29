"""Plants backdated payout history, for the rule tests and the rule evaluation.

The ledger refuses a backdated entry, even from the admin role. So this switches every
trigger off for one transaction (`session_replication_role = replica`, which only a
superuser can set). Foreign keys go off with them: an entry with no lines, or a line
pointing at nothing, would be accepted. So it touches only the test database, and it
checks what it wrote before committing. Nothing else may open a way around the
triggers.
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


INSERT_PAYMENT = text(
    "INSERT INTO payment_transaction (id, client_id, external_ref, kind, debit_account_id, "
    "credit_account_id, currency, amount_minor, counterparty_ref, description, actor, state, "
    "created_at) VALUES (:id, :seeder, :external_ref, :kind, :debit_account, :credit_account, "
    ":currency, :amount_minor, :counterparty, 'seeded history', :seeder, "
    "'AWAITING_SETTLEMENT', :posted_at)"
)
INSERT_ENTRY = text(
    "INSERT INTO journal_entry (id, description, actor, posted_at, transaction_id) "
    "VALUES (:id, 'seeded history', :seeder, :posted_at, :payment_id)"
)
INSERT_LINE = text(
    "INSERT INTO journal_line (entry_id, account_id, currency, direction, amount_minor) "
    "VALUES (:entry_id, :account_id, :currency, CAST(:direction AS line_direction), :amount)"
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

# What the ledger's own check and its foreign keys would have refused, for the entries
# this transaction wrote.
PROBLEMS = text(
    """
    WITH mine AS (
        SELECT id, reverses_entry_id FROM journal_entry
         WHERE created_xact = pg_current_xact_id()::text::bigint
    )
    SELECT 'an entry has fewer than two lines' FROM mine e
     WHERE (SELECT count(*) FROM journal_line l WHERE l.entry_id = e.id) < 2
    UNION
    SELECT 'an entry does not balance'
      FROM journal_line l JOIN mine e ON e.id = l.entry_id
     GROUP BY l.entry_id, l.currency
    HAVING sum(CASE l.direction WHEN 'DEBIT' THEN l.amount_minor ELSE -l.amount_minor END) <> 0
    UNION
    SELECT 'a line names a missing account, or one in another currency'
      FROM journal_line l JOIN mine e ON e.id = l.entry_id
     WHERE NOT EXISTS (
        SELECT 1 FROM account a WHERE a.id = l.account_id AND a.currency = l.currency)
    UNION
    SELECT 'an entry reverses a missing entry' FROM mine e
     WHERE e.reverses_entry_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM journal_entry o WHERE o.id = e.reverses_entry_id)
    """
)
# The ledger's own rule that a payment and its entry agree, run by hand.
AGREEMENT = text(
    "SELECT payment_check_agreement(transaction_id) FROM journal_entry "
    "WHERE created_xact = pg_current_xact_id()::text::bigint AND transaction_id IS NOT NULL"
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
    entries = []
    for payout in payouts:
        payment_id, entry_id = uuid4(), uuid4()
        row = {
            "id": payment_id,
            "seeder": SEEDER,
            "external_ref": f"seed-{payment_id}",
            "kind": payout.kind,
            "debit_account": payout.debit_account,
            "credit_account": payout.credit_account,
            "currency": payout.currency,
            "amount_minor": payout.amount_minor,
            "counterparty": payout.counterparty,
            "posted_at": payout.posted_at,
        }
        conn.execute(INSERT_PAYMENT, row)
        conn.execute(
            INSERT_ENTRY,
            {
                "id": entry_id,
                "seeder": SEEDER,
                "posted_at": payout.posted_at,
                "payment_id": payment_id,
            },
        )
        for account_id, direction in (
            (payout.debit_account, "DEBIT"),
            (payout.credit_account, "CREDIT"),
        ):
            conn.execute(
                INSERT_LINE,
                {
                    "entry_id": entry_id,
                    "account_id": account_id,
                    "currency": payout.currency,
                    "direction": direction,
                    "amount": payout.amount_minor,
                },
            )
        entries.append(entry_id)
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
