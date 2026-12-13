"""The database enforces the ledger rules, for the app role, on real commits.

Each rule also has a "breaks without it" test: as admin, inside a transaction that is
always rolled back, remove the protection and show that the bad write then succeeds.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID, uuid4

import psycopg
import pytest
from ledger_sql import (
    Line,
    balance,
    constraint_of,
    credit,
    debit,
    funded_wallet,
    insert_entry,
    insert_lines,
    mirrored,
    open_account,
    post,
    redefine_check,
    run_checks_now,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError


@contextmanager
def rejected_with(constraint: str) -> Iterator[None]:
    with pytest.raises(IntegrityError) as caught:
        yield
    assert constraint_of(caught.value) == constraint


@pytest.fixture
def pair(app_engine: Engine) -> tuple[UUID, UUID]:
    """Two accounts that may go negative, for tests that are not about balances."""
    with app_engine.begin() as conn:
        return open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)


def transfer(pair: tuple[UUID, UUID], amount: int = 100) -> list[Line]:
    return [debit(pair[0], amount), credit(pair[1], amount)]


# --- balanced, complete, sealed entries ---------------------------------------------


def test_a_balanced_entry_commits_and_moves_balances(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        wallet, cash = funded_wallet(conn, 500)
    with app_engine.connect() as conn:
        assert (balance(conn, wallet), balance(conn, cash)) == (500, 500)


def test_an_account_without_lines_has_a_zero_balance(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        assert balance(conn, open_account(conn)) == 0


def test_unbalanced_entry_is_rejected(app_engine: Engine, pair: tuple[UUID, UUID]) -> None:
    with rejected_with("ledger_entry_balanced"), app_engine.begin() as conn:
        post(conn, [debit(pair[0], 100), credit(pair[1], 99)])


def test_each_currency_must_balance_separately(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        rupees = open_account(conn, allow_negative=True)
        dollars = open_account(conn, currency="USD", allow_negative=True)
    with rejected_with("ledger_entry_balanced"), app_engine.begin() as conn:
        post(conn, [debit(rupees, 100), credit(dollars, 100, "USD")])


@pytest.mark.parametrize("line_count", [0, 1])
def test_entry_needs_two_lines(
    app_engine: Engine, pair: tuple[UUID, UUID], line_count: int
) -> None:
    with rejected_with("ledger_entry_min_lines"), app_engine.begin() as conn:
        post(conn, transfer(pair)[:line_count])


def test_lines_cannot_be_added_to_a_committed_entry(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with app_engine.begin() as conn:
        entry = post(conn, transfer(pair))
    with rejected_with("ledger_entry_sealed"), app_engine.begin() as conn:
        insert_lines(conn, entry, transfer(pair))  # balanced: only sealing can reject it


def test_running_checks_early_does_not_let_later_lines_through(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with rejected_with("ledger_entry_balanced"), app_engine.begin() as conn:
        entry = post(conn, transfer(pair))
        run_checks_now(conn)
        insert_lines(conn, entry, [debit(pair[0], 1)])


def test_lines_added_after_re_deferring_are_checked_at_commit(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with rejected_with("ledger_entry_balanced"), app_engine.begin() as conn:
        entry = post(conn, transfer(pair))
        run_checks_now(conn)
        conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
        insert_lines(conn, entry, [debit(pair[0], 1)])


def test_rolling_back_an_early_check_re_queues_it(app_engine: Engine) -> None:
    """Rolling back to a savepoint releases the account locks, so the check must run again."""
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        sink = open_account(conn)
    spend = [debit(wallet, 100), credit(sink, 100)]

    with rejected_with("account_balance_sign"), app_engine.begin() as first:
        post(first, spend)
        savepoint = first.begin_nested()
        run_checks_now(first)  # passes: the other spend has not happened yet
        savepoint.rollback()
        with app_engine.begin() as second:
            post(second, spend)
    with app_engine.connect() as conn:
        assert balance(conn, wallet) == 0


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_only_read_committed_postings_are_accepted(
    app_engine: Engine, pair: tuple[UUID, UUID], level: str
) -> None:
    """A fixed snapshot would let the balance check miss concurrently committed lines."""
    engine = app_engine.execution_options(isolation_level=level)
    with rejected_with("ledger_isolation_level"), engine.begin() as conn:
        post(conn, transfer(pair))


# --- balance sign, currency, amounts, attribution -------------------------------------


def test_overdraft_is_rejected(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        sink = open_account(conn)
    with rejected_with("account_balance_sign"), app_engine.begin() as conn:
        post(conn, [debit(wallet, 101), credit(sink, 101)])
    with app_engine.connect() as conn:
        assert balance(conn, wallet) == 100


def test_account_that_allows_negatives_may_go_negative(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with app_engine.begin() as conn:
        post(conn, transfer(pair))
    with app_engine.connect() as conn:
        assert (balance(conn, pair[0]), balance(conn, pair[1])) == (-100, 100)


@pytest.mark.parametrize("missing_account", [False, True])
def test_line_must_use_an_existing_account_in_its_currency(
    app_engine: Engine, pair: tuple[UUID, UUID], missing_account: bool
) -> None:
    target = UUID(int=0) if missing_account else pair[0]
    with rejected_with("fk_journal_line_account_id_account"), app_engine.begin() as conn:
        post(conn, [debit(target, 5, "USD"), credit(pair[1], 5, "USD")])


@pytest.mark.parametrize("amount", [0, -5])
def test_line_amounts_must_be_positive(
    app_engine: Engine, pair: tuple[UUID, UUID], amount: int
) -> None:
    with rejected_with("ck_journal_line_amount_positive"), app_engine.begin() as conn:
        post(conn, transfer(pair, amount))


def test_entry_needs_a_named_actor(app_engine: Engine) -> None:
    with rejected_with("ck_journal_entry_actor_not_blank"), app_engine.begin() as conn:
        insert_entry(conn, actor="  ")


# --- reversals ------------------------------------------------------------------------


def committed_entry(engine: Engine, lines: list[Line]) -> UUID:
    with engine.begin() as conn:
        return post(conn, lines)


def line_snapshot(conn: Connection, entry: UUID) -> list[tuple[object, ...]]:
    rows = conn.execute(
        text("SELECT * FROM journal_line WHERE entry_id = :id ORDER BY id"), {"id": entry}
    )
    return [tuple(row) for row in rows]


def test_a_mirror_reversal_nets_to_zero_and_leaves_the_original_alone(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    original = committed_entry(app_engine, transfer(pair))
    with app_engine.connect() as conn:
        before = line_snapshot(conn, original)
    with app_engine.begin() as conn:
        post(conn, mirrored(transfer(pair)), reverses=original)
    with app_engine.connect() as conn:
        assert line_snapshot(conn, original) == before
        assert (balance(conn, pair[0]), balance(conn, pair[1])) == (0, 0)


def not_mirrors(pair: tuple[UUID, UUID]) -> dict[str, tuple[list[Line], list[Line]]]:
    """Name -> (original lines, reversal lines) that do not mirror each other."""
    whole, half, other = transfer(pair), transfer(pair, 50), transfer(pair, 30)
    return {
        "partial": (whole, mirrored(half)),
        "same-direction": (whole, whole),
        "split": (whole, mirrored(half + half)),
        "subset": (whole + other, mirrored(whole)),  # caught comparing mirror to reversal
        "superset": (whole, mirrored(whole) + other),  # caught comparing reversal to mirror
        "duplicate-lines": (half + half, mirrored(half)),  # caught only because of EXCEPT ALL
    }


@pytest.mark.parametrize(
    "case", ["partial", "same-direction", "split", "subset", "superset", "duplicate-lines"]
)
def test_a_reversal_must_mirror_exactly(
    app_engine: Engine, pair: tuple[UUID, UUID], case: str
) -> None:
    original_lines, reversal_lines = not_mirrors(pair)[case]
    original = committed_entry(app_engine, original_lines)
    with rejected_with("ledger_reversal_mirror"), app_engine.begin() as conn:
        post(conn, reversal_lines, reverses=original)


def test_an_entry_is_reversed_at_most_once(app_engine: Engine, pair: tuple[UUID, UUID]) -> None:
    original = committed_entry(app_engine, transfer(pair))
    with app_engine.begin() as conn:
        post(conn, mirrored(transfer(pair)), reverses=original)
    with rejected_with("uq_journal_entry_reverses_entry_id"), app_engine.begin() as conn:
        post(conn, mirrored(transfer(pair)), reverses=original)


def test_a_reversal_cannot_be_reversed(app_engine: Engine, pair: tuple[UUID, UUID]) -> None:
    original = committed_entry(app_engine, transfer(pair))
    with app_engine.begin() as conn:
        reversal = post(conn, mirrored(transfer(pair)), reverses=original)
    with rejected_with("ledger_reversal_of_reversal"), app_engine.begin() as conn:
        post(conn, transfer(pair), reverses=reversal)


# --- append-only ----------------------------------------------------------------------

MUTATIONS = [
    "UPDATE journal_line SET amount_minor = 1",
    "DELETE FROM journal_line",
    "TRUNCATE journal_line",
    "UPDATE journal_entry SET actor = 'someone else'",
    "DELETE FROM journal_entry",
    "TRUNCATE journal_entry CASCADE",
]


@pytest.mark.parametrize("statement", MUTATIONS)
def test_app_role_has_no_way_to_change_history(app_engine: Engine, statement: str) -> None:
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as caught:
        conn.execute(text(statement))
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


@pytest.mark.parametrize("statement", MUTATIONS)
def test_even_the_admin_role_is_stopped_by_the_trigger(
    app_engine: Engine, admin_conn: Connection, pair: tuple[UUID, UUID], statement: str
) -> None:
    committed_entry(app_engine, transfer(pair))
    with rejected_with("ledger_immutable"):
        admin_conn.execute(text(statement))


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO journal_entry (id, description, actor, posted_at) "
        "VALUES (gen_random_uuid(), 'x', 'x', now() - interval '1 year')",
        "INSERT INTO journal_entry (id, description, actor, created_xact) "
        "VALUES (gen_random_uuid(), 'x', 'x', 1)",
        "INSERT INTO journal_line (id, entry_id, account_id, currency, direction, amount_minor) "
        "OVERRIDING SYSTEM VALUE "
        "VALUES (1, gen_random_uuid(), gen_random_uuid(), 'INR', 'DEBIT', 1)",
        "INSERT INTO account (id, code, name, type, currency) "
        "VALUES (gen_random_uuid(), 'forged-id', 'x', 'ASSET', 'INR')",
        "INSERT INTO account (code, name, type, currency, created_at) "
        "VALUES ('forged-date', 'x', 'ASSET', 'INR', now() - interval '1 year')",
        "INSERT INTO idempotency_key (client_id, key, request_fingerprint, entry_id, created_at) "
        "VALUES ('c', 'k', repeat('a', 64), gen_random_uuid(), now() - interval '1 year')",
    ],
)
def test_app_role_cannot_forge_server_controlled_columns(
    app_engine: Engine, statement: str
) -> None:
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as caught:
        conn.execute(text(statement))
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


def test_app_role_can_call_no_ledger_function_but_the_settlement_lock(app_engine: Engine) -> None:
    with app_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT p.proname, has_function_privilege('veriledger_app', p.oid, 'EXECUTE') "
                "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'public'"
            )
        ).all()
    assert rows
    # The one exception: the lock that orders one bank account's settlement work. It
    # changes nothing (ADR-0008).
    assert [name for name, allowed in rows if allowed] == ["settlement_lock_account"]


# --- each protection is what does the rejecting ---------------------------------------

DROP_LINE_CHECK = "DROP TRIGGER journal_line_check ON journal_line"
DROP_ENTRY_CHECK = "DROP TRIGGER journal_entry_check ON journal_entry"


def test_without_the_checks_an_unbalanced_entry_is_accepted(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    admin_conn.execute(text(DROP_LINE_CHECK))
    admin_conn.execute(text(DROP_ENTRY_CHECK))
    post(admin_conn, [debit(pair[0], 100), credit(pair[1], 99)])
    run_checks_now(admin_conn)


def test_without_the_line_check_the_early_check_bypass_works(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    admin_conn.execute(text(DROP_LINE_CHECK))
    entry = post(admin_conn, transfer(pair))
    run_checks_now(admin_conn)
    insert_lines(admin_conn, entry, [debit(pair[0], 1)])


def test_without_the_line_check_a_committed_entry_can_be_extended(
    app_engine: Engine, admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    entry = committed_entry(app_engine, transfer(pair))
    admin_conn.execute(text(DROP_LINE_CHECK))
    insert_lines(admin_conn, entry, transfer(pair))
    run_checks_now(admin_conn)


def test_without_the_checks_an_overdraft_is_accepted(
    app_engine: Engine, admin_conn: Connection
) -> None:
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        sink = open_account(conn)
    admin_conn.execute(text(DROP_LINE_CHECK))
    admin_conn.execute(text(DROP_ENTRY_CHECK))
    post(admin_conn, [debit(wallet, 101), credit(sink, 101)])
    run_checks_now(admin_conn)
    assert balance(admin_conn, wallet) == -1


def test_without_the_composite_key_a_wrong_currency_is_accepted(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    admin_conn.execute(
        text("ALTER TABLE journal_line DROP CONSTRAINT fk_journal_line_account_id_account")
    )
    post(admin_conn, [debit(pair[0], 5, "USD"), credit(pair[1], 5, "USD")])
    run_checks_now(admin_conn)


def test_without_the_unique_key_an_entry_can_be_reversed_twice(
    app_engine: Engine, admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    original = committed_entry(app_engine, transfer(pair))
    with app_engine.begin() as conn:
        post(conn, mirrored(transfer(pair)), reverses=original)
    admin_conn.execute(
        text("ALTER TABLE journal_entry DROP CONSTRAINT uq_journal_entry_reverses_entry_id")
    )
    post(admin_conn, mirrored(transfer(pair)), reverses=original)
    run_checks_now(admin_conn)


@pytest.mark.parametrize(
    ("table", "statement"),
    [
        ("journal_line", "UPDATE journal_line SET amount_minor = 1 WHERE entry_id = :id"),
        ("journal_line", "DELETE FROM journal_line WHERE entry_id = :id"),
        ("journal_entry", "UPDATE journal_entry SET actor = 'x' WHERE id = :id"),
    ],
)
def test_without_the_immutability_trigger_history_can_be_changed(
    app_engine: Engine,
    admin_conn: Connection,
    pair: tuple[UUID, UUID],
    table: str,
    statement: str,
) -> None:
    entry = committed_entry(app_engine, transfer(pair))
    admin_conn.execute(text(f"DROP TRIGGER {table}_immutable ON {table}"))
    try:
        result = admin_conn.execute(text(statement), {"id": entry})
    except DBAPIError as error:
        pytest.fail(f"still blocked after dropping the trigger: {constraint_of(error)}")
    assert result.rowcount > 0


# --- an entry is open only in the transaction that created it ------------------------


def current_xact(conn: Connection) -> int:
    xact: int = conn.execute(text("SELECT pg_current_xact_id()::text::bigint")).scalar_one()
    return xact


def restore_entry(conn: Connection, lines: list[Line], *, created_xact: int) -> UUID:
    """Load an entry the way a logical restore does: triggers off, stored values kept."""
    conn.execute(text("SET LOCAL session_replication_role = replica"))
    entry_id = uuid4()
    conn.execute(
        text(
            "INSERT INTO journal_entry (id, description, actor, created_xact, posted_at) "
            "VALUES (:id, 'restored', 'restore', :xact, now() - interval '1 year')"
        ),
        {"id": entry_id, "xact": created_xact},
    )
    insert_lines(conn, entry_id, lines)
    conn.execute(text("SET LOCAL session_replication_role = origin"))
    return entry_id


SAME_TRANSACTION_RULE = "AND created_xact = pg_current_xact_id()::text::bigint"
START_TIME_RULE = "OR v_entry.posted_at <> transaction_timestamp() THEN"


def test_a_reversal_cannot_be_checked_before_its_original_is_sealed(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """The attack: check a reversal early, then add lines to its original."""
    with rejected_with("ledger_reversal_same_transaction"), app_engine.begin() as conn:
        original = post(conn, transfer(pair))
        post(conn, mirrored(transfer(pair)), reverses=original)
        run_checks_now(conn)
        insert_lines(conn, original, transfer(pair, 40))


def test_without_the_rule_a_reversal_stops_mirroring_its_original(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    redefine_check(admin_conn, SAME_TRANSACTION_RULE, "AND false")
    original = post(admin_conn, transfer(pair))
    reversal = post(admin_conn, mirrored(transfer(pair)), reverses=original)
    run_checks_now(admin_conn)
    insert_lines(admin_conn, original, transfer(pair, 40))
    run_checks_now(admin_conn)  # only the original is checked again, and it is fine
    assert (len(line_snapshot(admin_conn, original)), len(line_snapshot(admin_conn, reversal))) == (
        4,
        2,
    )


def test_a_restored_entry_stays_sealed_when_its_transaction_id_comes_round(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    entry = restore_entry(admin_conn, transfer(pair), created_xact=current_xact(admin_conn))
    insert_lines(admin_conn, entry, transfer(pair))
    with rejected_with("ledger_entry_sealed"):
        run_checks_now(admin_conn)


def test_without_the_start_time_a_restored_entry_can_be_extended(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    redefine_check(admin_conn, START_TIME_RULE, "THEN")
    entry = restore_entry(admin_conn, transfer(pair), created_xact=current_xact(admin_conn))
    insert_lines(admin_conn, entry, transfer(pair))
    run_checks_now(admin_conn)


# "From an earlier transaction" cannot be tested with `<` on transaction ids or start
# times: these two legitimate reversals would then be refused.


def test_an_entry_committed_after_the_reverser_began_can_be_reversed(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with app_engine.begin() as reverser:
        open_account(reverser)  # this transaction now has an id and a start time
        original = committed_entry(app_engine, transfer(pair))  # a later id and start
        post(reverser, mirrored(transfer(pair)), reverses=original)


def test_a_restored_entry_can_still_be_reversed(
    admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    """After a restore the new cluster's transaction ids are below the stored ones."""
    entry = restore_entry(admin_conn, transfer(pair), created_xact=9_000_000_000_000_000_000)
    post(admin_conn, mirrored(transfer(pair)), reverses=entry)
    run_checks_now(admin_conn)


# --- the remaining rules, each removed to show it is what rejects ----------------------


def test_without_the_mirror_check_any_reversal_is_accepted(
    app_engine: Engine, admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    original = committed_entry(app_engine, transfer(pair))
    redefine_check(
        admin_conn,
        "(SELECT * FROM mine EXCEPT ALL SELECT * FROM mirror)",
        "(SELECT * FROM mine WHERE false)",
    )
    redefine_check(
        admin_conn,
        "(SELECT * FROM mirror EXCEPT ALL SELECT * FROM mine)",
        "(SELECT * FROM mirror WHERE false)",
    )
    post(admin_conn, mirrored(transfer(pair, 1)), reverses=original)
    run_checks_now(admin_conn)


def test_without_its_rule_a_reversal_can_be_reversed(
    app_engine: Engine, admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    original = committed_entry(app_engine, transfer(pair))
    with app_engine.begin() as conn:
        reversal = post(conn, mirrored(transfer(pair)), reverses=original)
    redefine_check(admin_conn, "AND reverses_entry_id IS NOT NULL", "AND false")
    post(admin_conn, transfer(pair), reverses=reversal)
    run_checks_now(admin_conn)


def test_without_the_minimum_an_empty_entry_is_accepted(admin_conn: Connection) -> None:
    redefine_check(admin_conn, "< 2 THEN", "< 0 THEN")
    post(admin_conn, [])
    run_checks_now(admin_conn)


@pytest.mark.parametrize(
    ("constraint", "table"),
    [
        ("ck_journal_line_amount_positive", "journal_line"),
        ("ck_journal_entry_actor_not_blank", "journal_entry"),
    ],
)
def test_without_the_check_constraint_a_bad_value_is_accepted(
    admin_conn: Connection, pair: tuple[UUID, UUID], constraint: str, table: str
) -> None:
    admin_conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {constraint}"))
    if table == "journal_line":
        post(admin_conn, transfer(pair, 0))
    else:
        insert_lines(admin_conn, insert_entry(admin_conn, actor="  "), transfer(pair))
    run_checks_now(admin_conn)


TRUNCATE_GUARDED = (
    "journal_entry",
    "journal_line",
    "idempotency_key",
    "reconciliation_anomalies",
    "settlement_match",
    "review_case",
    "case_decision",
    "case_approval",
)


@pytest.mark.parametrize("kept", TRUNCATE_GUARDED)
def test_each_truncate_trigger_holds_on_its_own(
    app_engine: Engine, admin_conn: Connection, pair: tuple[UUID, UUID], kept: str
) -> None:
    """TRUNCATE ... CASCADE reaches all of these tables, so a test must keep one at a time."""
    committed_entry(app_engine, transfer(pair))
    for table in set(TRUNCATE_GUARDED) - {kept}:
        admin_conn.execute(text(f"DROP TRIGGER {table}_no_truncate ON {table}"))
    with rejected_with("ledger_immutable"):
        admin_conn.execute(text("TRUNCATE journal_entry CASCADE"))


def test_without_the_truncate_triggers_history_can_be_erased(
    app_engine: Engine, admin_conn: Connection, pair: tuple[UUID, UUID]
) -> None:
    committed_entry(app_engine, transfer(pair))
    for table in TRUNCATE_GUARDED:
        admin_conn.execute(text(f"DROP TRIGGER {table}_no_truncate ON {table}"))
    admin_conn.execute(text("TRUNCATE journal_entry CASCADE"))
    assert admin_conn.execute(text("SELECT count(*) FROM journal_line")).scalar_one() == 0
