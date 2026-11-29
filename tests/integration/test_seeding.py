"""The history-seeding helper. It switches every trigger off, so it must refuse the wrong
database and must not commit anything the ledger would have refused."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import seeding
from ledger_sql import constraint_of, open_account
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

AT = datetime(2026, 3, 1, 12, tzinfo=UTC)


@pytest.fixture
def pair(app_engine: Engine) -> tuple[UUID, UUID]:
    with app_engine.begin() as conn:
        return open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)


def planted_rows(conn: Connection, entry: UUID) -> tuple[object, ...]:
    row = conn.execute(
        text(
            "SELECT e.posted_at, p.kind, p.state, p.counterparty_ref, p.amount_minor "
            "FROM journal_entry e JOIN payment_transaction p ON p.id = e.transaction_id "
            "WHERE e.id = :id"
        ),
        {"id": entry},
    ).one()
    return tuple(row)


def test_a_seeded_payout_is_backdated_and_settles_a_payment(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    [entry] = seeding.seed(
        admin_engine, [seeding.Payout(*pair, AT, amount_minor=250, counterparty="cp-9")]
    )
    with app_engine.connect() as conn:
        assert planted_rows(conn, entry) == (AT, "PAYOUT", "AWAITING_SETTLEMENT", "cp-9", 250)
        lines = conn.execute(
            text(
                "SELECT account_id, direction, amount_minor FROM journal_line "
                "WHERE entry_id = :id ORDER BY direction"
            ),
            {"id": entry},
        ).all()
    assert [tuple(line) for line in lines] == [(pair[0], "DEBIT", 250), (pair[1], "CREDIT", 250)]


def test_a_seeded_reversal_mirrors_its_original(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with seeding.seeding(admin_engine) as conn:
        [entry] = seeding.plant(conn, [seeding.Payout(*pair, AT)])
        reversal = seeding.reverse(conn, entry, AT)
    with app_engine.connect() as conn:
        mirrored = conn.execute(
            text(
                "SELECT count(*) FROM journal_line r JOIN journal_line o "
                "ON o.entry_id = :entry AND o.account_id = r.account_id "
                "AND o.amount_minor = r.amount_minor AND o.direction <> r.direction "
                "WHERE r.entry_id = :reversal"
            ),
            {"entry": entry, "reversal": reversal},
        ).scalar_one()
    assert mirrored == 2


def test_it_refuses_any_database_but_the_test_one(
    admin_engine: Engine, pair: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(seeding, "TEST_DATABASE", "some_other_database")
    with pytest.raises(RuntimeError, match="only seeds some_other_database"):
        seeding.seed(admin_engine, [seeding.Payout(*pair, AT)])


# what is broken after planting -> the problem the helper must report
CORRUPTIONS = {
    "DELETE FROM journal_line WHERE entry_id = :id AND direction = 'CREDIT'": "fewer than two",
    "UPDATE journal_line SET amount_minor = amount_minor + 1 "
    "WHERE entry_id = :id AND direction = 'CREDIT'": "does not balance",
    "UPDATE journal_line SET account_id = gen_random_uuid() "
    "WHERE entry_id = :id AND direction = 'CREDIT'": "missing account",
    "UPDATE journal_entry SET transaction_id = gen_random_uuid() WHERE id = :id": "does not exist",
    "UPDATE journal_entry SET reverses_entry_id = gen_random_uuid() "
    "WHERE id = :id": "reverses a missing entry",
    "UPDATE payment_transaction SET amount_minor = amount_minor + 1 WHERE id = "
    "(SELECT transaction_id FROM journal_entry WHERE id = :id)": "does not match payment",
}


@pytest.mark.parametrize("corruption", CORRUPTIONS)
def test_it_commits_nothing_the_ledger_would_have_refused(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID], corruption: str
) -> None:
    planted: list[UUID] = []

    def plant_then_corrupt() -> None:
        with seeding.seeding(admin_engine) as conn:
            planted.extend(seeding.plant(conn, [seeding.Payout(*pair, AT)]))
            conn.execute(text(corruption), {"id": planted[0]})

    with pytest.raises(RuntimeError, match=CORRUPTIONS[corruption]):
        plant_then_corrupt()
    with app_engine.connect() as conn:
        found = conn.execute(
            text("SELECT count(*) FROM journal_entry WHERE id = :id"), {"id": planted[0]}
        ).scalar_one()
    assert found == 0


def test_the_triggers_come_back_when_its_transaction_ends(
    admin_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    seeding.seed(admin_engine, [seeding.Payout(*pair, AT)])
    with admin_engine.connect() as conn:
        assert conn.execute(text("SHOW session_replication_role")).scalar_one() == "origin"


def test_planting_outside_its_transaction_is_refused(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    """Without the replica setting the ledger refuses a backdated entry, even from admin."""
    seeding.plant(admin_conn, [seeding.Payout(*pair, AT)])
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert constraint_of(caught.value) == "ledger_entry_sealed"
