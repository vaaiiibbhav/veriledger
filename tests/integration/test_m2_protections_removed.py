"""What gets through when an M2 protection is removed. Each test drops one inside a
rolled-back admin transaction and then does the thing it exists to prevent.

Others live beside the rule they guard: the agreement, transition and unique-entry
rules in test_payment_rules.py, the outbox in test_outbox.py, and the audit log's own
protection in test_audit_log.py.
"""

from uuid import UUID, uuid4

import pytest
from constraint_cases import MALFORMED_KEYS, MALFORMED_PAYMENTS
from ledger_sql import (
    Payment,
    constraint_of,
    credit,
    debit,
    insert_payment,
    new_payment,
    open_account,
    post,
    run_checks_now,
    set_state,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

LOGGED = text("SELECT count(*) FROM audit_log WHERE table_name = :table_name AND row_id = :row_id")


def logged(conn: Connection, table: str, row_id: object) -> int:
    count: int = conn.execute(LOGGED, {"table_name": table, "row_id": str(row_id)}).scalar_one()
    return count


def new_row(conn: Connection, table: str) -> object:
    if table == "payment_transaction":
        return new_payment(conn).id
    if table == "journal_entry":
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        return post(conn, [debit(a, 1), credit(b, 1)])
    key_id = uuid4().hex[:16]
    conn.execute(
        text(
            "INSERT INTO api_key (id, client_id, secret_hash, scopes) "
            "VALUES (:id, 'tests', repeat('a', 64), ARRAY['read'])"
        ),
        {"id": key_id},
    )
    return key_id


@pytest.mark.parametrize("table", ["journal_entry", "payment_transaction", "api_key"])
def test_each_audit_trigger_is_what_writes_the_row(admin_conn: Connection, table: str) -> None:
    """The account trigger is shown in test_audit_log.py."""
    with_trigger = new_row(admin_conn, table)
    run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    assert logged(admin_conn, table, with_trigger) == 1
    admin_conn.execute(text(f"DROP TRIGGER {table}_audit ON {table}"))
    without_trigger = new_row(admin_conn, table)
    assert logged(admin_conn, table, without_trigger) == 0


@pytest.fixture
def accepted(app_engine: Engine) -> Payment:
    with app_engine.begin() as conn:
        return new_payment(conn)


def test_without_the_trigger_a_payment_can_be_deleted(admin_conn: Connection) -> None:
    payment = insert_payment(admin_conn)  # uncommitted, so nothing else refers to it
    run_checks_now(admin_conn)
    admin_conn.execute(text("DROP TRIGGER payment_transaction_immutable ON payment_transaction"))
    admin_conn.execute(text("DELETE FROM payment_transaction WHERE id = :id"), {"id": payment})


def test_the_truncate_guard_on_payments_works_by_itself(admin_conn: Connection) -> None:
    """CASCADE also reaches the journal, the registry, the risk flags and the settlement
    records, whose own guards would hide whether this one does anything. So they go
    first."""
    for table in (
        "journal_entry",
        "journal_line",
        "idempotency_key",
        "reconciliation_anomalies",
        "settlement_match",
        "reconciliation_exception",
        "review_case",
        "case_decision",
        "case_approval",
    ):
        admin_conn.execute(text(f"DROP TRIGGER {table}_no_truncate ON {table}"))
    truncate = text("TRUNCATE payment_transaction CASCADE")
    with pytest.raises(IntegrityError) as caught, admin_conn.begin_nested():
        admin_conn.execute(truncate)
    assert constraint_of(caught.value) == "ledger_immutable"
    admin_conn.execute(text("DROP TRIGGER payment_transaction_no_truncate ON payment_transaction"))
    admin_conn.execute(truncate)


def test_without_the_unique_constraint_an_external_ref_is_accepted_twice(
    admin_conn: Connection,
) -> None:
    admin_conn.execute(
        text("ALTER TABLE payment_transaction DROP CONSTRAINT uq_payment_transaction_client_id")
    )
    ref = f"ref-{uuid4()}"
    insert_payment(admin_conn, external_ref=ref)
    insert_payment(admin_conn, external_ref=ref)


def test_without_the_check_a_claim_can_name_two_results(
    admin_conn: Connection, accepted: Payment
) -> None:
    admin_conn.execute(
        text("ALTER TABLE idempotency_key DROP CONSTRAINT ck_idempotency_key_one_result")
    )
    a, b = (
        open_account(admin_conn, allow_negative=True),
        open_account(admin_conn, allow_negative=True),
    )
    entry: UUID = post(admin_conn, [debit(a, 1), credit(b, 1)])
    admin_conn.execute(
        text(
            "INSERT INTO idempotency_key "
            "(client_id, key, request_fingerprint, entry_id, payment_id) "
            "VALUES ('tests', :key, repeat('a', 64), :entry, :payment)"
        ),
        {"key": str(uuid4()), "entry": entry, "payment": accepted.id},
    )


@pytest.mark.parametrize(("change", "constraint"), MALFORMED_PAYMENTS)
def test_without_its_constraint_a_malformed_payment_is_stored(
    admin_conn: Connection, change: dict[str, object], constraint: str
) -> None:
    admin_conn.execute(text(f"ALTER TABLE payment_transaction DROP CONSTRAINT {constraint}"))
    insert_payment(admin_conn, **change)
    run_checks_now(admin_conn)


def test_without_the_check_a_payment_can_use_one_account_twice(admin_conn: Connection) -> None:
    admin_conn.execute(
        text(
            "ALTER TABLE payment_transaction "
            "DROP CONSTRAINT ck_payment_transaction_distinct_accounts"
        )
    )
    account = open_account(admin_conn)
    insert_payment(admin_conn, debit_account_id=account, credit_account_id=account)
    run_checks_now(admin_conn)


def test_without_the_check_a_failed_payment_needs_no_error_code(
    admin_conn: Connection, accepted: Payment
) -> None:
    admin_conn.execute(
        text(
            "ALTER TABLE payment_transaction "
            "DROP CONSTRAINT ck_payment_transaction_error_matches_state"
        )
    )
    set_state(admin_conn, accepted.id, "FAILED")
    run_checks_now(admin_conn)


@pytest.mark.parametrize(("change", "constraint"), MALFORMED_KEYS)
def test_without_its_constraint_a_malformed_key_is_stored(
    admin_conn: Connection, change: dict[str, object], constraint: str
) -> None:
    row: dict[str, object] = {
        "id": uuid4().hex[:16],
        "client_id": "tests",
        "secret_hash": "a" * 64,
        "scopes": ["read"],
    } | change
    admin_conn.execute(text(f"ALTER TABLE api_key DROP CONSTRAINT {constraint}"))
    admin_conn.execute(
        text(
            "INSERT INTO api_key (id, client_id, secret_hash, scopes) "
            "VALUES (:id, :client_id, :secret_hash, :scopes)"
        ),
        row,
    )


def test_without_the_check_an_unknown_topic_is_queued(admin_conn: Connection) -> None:
    admin_conn.execute(
        text("ALTER TABLE outbox_events DROP CONSTRAINT ck_outbox_events_topic_known")
    )
    admin_conn.execute(
        text("INSERT INTO outbox_events (topic, aggregate_id) VALUES ('made.up', :id)"),
        {"id": uuid4()},
    )


def test_without_the_key_a_claim_can_name_a_missing_payment(admin_conn: Connection) -> None:
    admin_conn.execute(
        text(
            "ALTER TABLE idempotency_key "
            "DROP CONSTRAINT fk_idempotency_key_payment_id_payment_transaction"
        )
    )
    admin_conn.execute(
        text(
            "INSERT INTO idempotency_key (client_id, key, request_fingerprint, payment_id) "
            "VALUES ('tests', :key, repeat('a', 64), :payment)"
        ),
        {"key": str(uuid4()), "payment": uuid4()},
    )
    run_checks_now(admin_conn)


def post_for_a_missing_payment(conn: Connection) -> None:
    a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
    post(conn, [debit(a, 1), credit(b, 1)], payment=uuid4())
    run_checks_now(conn)


def test_without_the_key_and_the_line_check_an_entry_can_name_a_missing_payment(
    admin_conn: Connection,
) -> None:
    """Two layers refuse this: the foreign key, and the agreement check on the lines."""
    admin_conn.execute(
        text(
            "ALTER TABLE journal_entry "
            "DROP CONSTRAINT fk_journal_entry_transaction_id_payment_transaction"
        )
    )
    with pytest.raises(IntegrityError) as caught, admin_conn.begin_nested():
        post_for_a_missing_payment(admin_conn)
    assert constraint_of(caught.value) == "payment_entry_agreement"
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    admin_conn.execute(text("DROP TRIGGER journal_line_agreement ON journal_line"))
    post_for_a_missing_payment(admin_conn)


@pytest.mark.parametrize(
    ("constraint", "table", "statement"),
    [
        (
            "ck_api_key_client_id_valid",
            "api_key",
            "INSERT INTO api_key (id, client_id, secret_hash, scopes) VALUES "
            "('fedcba9876543210', 'system:posting', repeat('a', 64), ARRAY['read'])",
        ),
        (
            "ck_outbox_events_closed_once",
            "outbox_events",
            "UPDATE outbox_events SET processed_at = now(), dead_lettered_at = now()",
        ),
    ],
)
def test_without_the_check_the_forbidden_row_is_stored(
    admin_conn: Connection, accepted: Payment, constraint: str, table: str, statement: str
) -> None:
    admin_conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {constraint}"))
    admin_conn.execute(text(statement))


def duplicate_key(conn: Connection, table: str) -> None:
    """Write a second row with the key of one that exists, and nothing else in common
    with it that another unique rule would refuse."""
    if table == "payment_transaction":
        payment = insert_payment(conn)
        # Its outbox event would be a second one for the payment, refused by the outbox's
        # own rule, so triggers are off for it (the key is checked by an index, not one).
        conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
        insert_payment(conn, id=payment)
    elif table == "api_key":
        key = new_row(conn, "api_key")
        conn.execute(text("INSERT INTO api_key SELECT * FROM api_key WHERE id = :id"), {"id": key})
    elif table == "risk_rule_config":
        conn.execute(text("INSERT INTO risk_rule_config VALUES ('DUPLICATE_PAYOUT', '{}')"))
    elif table == "outbox_events":
        new_payment(conn)  # queues an event
        conn.execute(
            text(
                "INSERT INTO outbox_events (id, topic, aggregate_id) OVERRIDING SYSTEM VALUE "
                "SELECT id, topic, gen_random_uuid() FROM outbox_events "
                "ORDER BY id DESC LIMIT 1"
            )
        )
    elif table == "audit_log":
        conn.execute(
            text(
                "INSERT INTO audit_log OVERRIDING SYSTEM VALUE "
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT 1"
            )
        )
    else:  # a model flag and a rule flag on one entry, under one id
        entry = new_row(conn, "journal_entry")
        run_checks_now(conn)
        conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
        for source, code, version, score in (
            ("MODEL", None, None, 0.5),
            ("RULE", "DUPLICATE_PAYOUT", 1, None),
        ):
            conn.execute(
                text(
                    "INSERT INTO reconciliation_anomalies (id, source, rule_code, rule_version, "
                    "anomaly_score, entry_id, evidence) OVERRIDING SYSTEM VALUE "
                    "VALUES (-1, :source, :code, :version, :score, :entry, '{}')"
                ),
                {
                    "source": source,
                    "code": code,
                    "version": version,
                    "score": score,
                    "entry": entry,
                },
            )


M2_PRIMARY_KEYS = [
    "audit_log",
    "api_key",
    "payment_transaction",
    "outbox_events",
    "reconciliation_anomalies",
    "risk_rule_config",
]


@pytest.mark.parametrize("table", M2_PRIMARY_KEYS)
def test_each_primary_key_refuses_a_second_row_with_its_key(
    admin_conn: Connection, table: str
) -> None:
    with pytest.raises(IntegrityError) as caught:
        duplicate_key(admin_conn, table)
    assert constraint_of(caught.value) == f"pk_{table}"


@pytest.mark.parametrize("table", M2_PRIMARY_KEYS)
def test_without_its_primary_key_a_table_takes_two_rows_with_one_key(
    admin_conn: Connection, table: str
) -> None:
    # CASCADE also drops the foreign keys that point at it, in this transaction only.
    admin_conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT pk_{table} CASCADE"))
    if table == "reconciliation_anomalies":
        # The copy would open a second case for the same id, which its own key refuses.
        admin_conn.execute(text("DROP TRIGGER reconciliation_anomalies_case ON " + table))
    duplicate_key(admin_conn, table)
