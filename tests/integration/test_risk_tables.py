"""The flag and threshold tables: what the database refuses, and what gets through when
each protection is removed."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from ledger_sql import constraint_of, credit, debit, open_account, post, run_checks_now
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

TABLE = "reconciliation_anomalies"
SELF = "the flagged entry itself"

RULE_FLAG: dict[str, Any] = {
    "source": "RULE",
    "rule_code": "DUPLICATE_PAYOUT",
    "rule_version": 1,
    "anomaly_score": None,
    "related_entry_id": None,
    "evidence": "{}",
}
MODEL_FLAG: dict[str, Any] = RULE_FLAG | {
    "source": "MODEL",
    "rule_code": None,
    "rule_version": None,
    "anomaly_score": 0.7,
}

INSERT_FLAG = text(
    "INSERT INTO reconciliation_anomalies (source, rule_code, rule_version, anomaly_score, "
    "entry_id, related_entry_id, evidence) VALUES (:source, :rule_code, :rule_version, "
    ":anomaly_score, :entry_id, :related_entry_id, CAST(:evidence AS jsonb)) RETURNING id"
)


def new_entry(conn: Connection) -> UUID:
    a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
    entry = post(conn, [debit(a, 1), credit(b, 1)])
    run_checks_now(conn)  # the ledger checks, so that DDL can follow in this transaction
    conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    return entry


def insert_flag(conn: Connection, entry: UUID, flag: dict[str, Any], **changes: Any) -> int:
    row = flag | {"entry_id": entry} | changes
    if row["related_entry_id"] == SELF:
        row["related_entry_id"] = entry
    flag_id: int = conn.execute(INSERT_FLAG, row).scalar_one()
    return flag_id


# name -> the flag, what is wrong with it, and the constraint that refuses it
MALFORMED: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
    "rule flag with a score": (RULE_FLAG, {"anomaly_score": 0.5}, "one_kind"),
    "rule flag without a code": (RULE_FLAG, {"rule_code": None}, "one_kind"),
    "rule flag without a version": (RULE_FLAG, {"rule_version": None}, "one_kind"),
    "model flag with a rule code": (MODEL_FLAG, {"rule_code": "VELOCITY_SPIKE"}, "one_kind"),
    "model flag with a rule version": (MODEL_FLAG, {"rule_version": 1}, "one_kind"),
    "model flag without a score": (MODEL_FLAG, {"anomaly_score": None}, "one_kind"),
    "unknown source": (RULE_FLAG, {"source": "GUESS"}, "one_kind"),
    "unknown rule": (RULE_FLAG, {"rule_code": "MADE_UP"}, "rule_code_known"),
    "rule version zero": (RULE_FLAG, {"rule_version": 0}, "rule_version_positive"),
    "score of zero": (MODEL_FLAG, {"anomaly_score": 0.0}, "score_in_range"),
    "score above one": (MODEL_FLAG, {"anomaly_score": 1.000001}, "score_in_range"),
    "score that is not a number": (MODEL_FLAG, {"anomaly_score": float("nan")}, "score_in_range"),
    "flag related to its own entry": (RULE_FLAG, {"related_entry_id": SELF}, "related_differs"),
    "evidence that is not an object": (RULE_FLAG, {"evidence": "[]"}, "evidence_is_object"),
}


@pytest.mark.parametrize("case", MALFORMED)
def test_a_malformed_flag_is_refused(admin_conn: Connection, case: str) -> None:
    flag, changes, name = MALFORMED[case]
    entry = new_entry(admin_conn)
    with pytest.raises(IntegrityError) as caught:
        insert_flag(admin_conn, entry, flag, **changes)
    assert constraint_of(caught.value) == f"ck_{TABLE}_{name}"


@pytest.mark.parametrize("case", MALFORMED)
def test_without_its_constraint_a_malformed_flag_gets_in(admin_conn: Connection, case: str) -> None:
    flag, changes, name = MALFORMED[case]
    entry = new_entry(admin_conn)
    admin_conn.execute(text(f"ALTER TABLE {TABLE} DROP CONSTRAINT ck_{TABLE}_{name}"))
    insert_flag(admin_conn, entry, flag, **changes)


@pytest.mark.parametrize("flag", [RULE_FLAG, MODEL_FLAG], ids=["rule", "model"])
def test_a_well_formed_flag_is_accepted_from_the_app_role(
    app_engine: Engine, flag: dict[str, Any]
) -> None:
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        entry = post(conn, [debit(a, 1), credit(b, 1)])
    with app_engine.begin() as conn:
        assert insert_flag(conn, entry, flag) > 0


def test_a_score_of_exactly_one_is_allowed(admin_conn: Connection) -> None:
    insert_flag(admin_conn, new_entry(admin_conn), MODEL_FLAG, anomaly_score=1.0)


def test_one_entry_can_carry_each_rule_once_and_one_model_flag(admin_conn: Connection) -> None:
    entry = new_entry(admin_conn)
    insert_flag(admin_conn, entry, RULE_FLAG)
    insert_flag(admin_conn, entry, RULE_FLAG, rule_code="VELOCITY_SPIKE")
    insert_flag(admin_conn, entry, MODEL_FLAG)


# flag -> the unique constraint or index that stops a second one, and how to remove it
SECOND: dict[str, tuple[dict[str, Any], str, str]] = {
    "same rule": (
        RULE_FLAG,
        f"uq_{TABLE}_rule_code",
        f"ALTER TABLE {TABLE} DROP CONSTRAINT uq_{TABLE}_rule_code",
    ),
    "model": (MODEL_FLAG, f"ix_{TABLE}_entry_id", f"DROP INDEX ix_{TABLE}_entry_id"),
}


@pytest.mark.parametrize("kind", SECOND)
def test_a_second_flag_of_a_kind_for_an_entry_is_refused(admin_conn: Connection, kind: str) -> None:
    flag, name, _ = SECOND[kind]
    entry = new_entry(admin_conn)
    insert_flag(admin_conn, entry, flag)
    with pytest.raises(IntegrityError) as caught:
        insert_flag(admin_conn, entry, flag)
    assert constraint_of(caught.value) == name


@pytest.mark.parametrize("kind", SECOND)
def test_without_the_unique_rule_a_second_flag_gets_in(admin_conn: Connection, kind: str) -> None:
    flag, _, removal = SECOND[kind]
    entry = new_entry(admin_conn)
    admin_conn.execute(text(removal))
    insert_flag(admin_conn, entry, flag)
    insert_flag(admin_conn, entry, flag)


FOREIGN_KEYS = {
    "entry_id": f"fk_{TABLE}_entry_id_journal_entry",
    "related_entry_id": f"fk_{TABLE}_related_entry_id_journal_entry",
}


@pytest.mark.parametrize("column", FOREIGN_KEYS)
def test_a_flag_names_only_entries_that_exist(admin_conn: Connection, column: str) -> None:
    entry = new_entry(admin_conn)
    with pytest.raises(IntegrityError) as caught:
        insert_flag(admin_conn, entry, RULE_FLAG, **{column: uuid4()})
    assert constraint_of(caught.value) == FOREIGN_KEYS[column]


@pytest.mark.parametrize("column", FOREIGN_KEYS)
def test_without_the_foreign_key_a_flag_names_nothing(admin_conn: Connection, column: str) -> None:
    entry = new_entry(admin_conn)
    admin_conn.execute(text(f"ALTER TABLE {TABLE} DROP CONSTRAINT {FOREIGN_KEYS[column]}"))
    insert_flag(admin_conn, entry, RULE_FLAG, **{column: uuid4()})


# statement -> the trigger that refuses it
MUTATIONS = {
    "UPDATE reconciliation_anomalies SET evidence = '{}' WHERE id = :id": f"{TABLE}_immutable",
    "DELETE FROM reconciliation_anomalies WHERE id = :id": f"{TABLE}_immutable",
    "TRUNCATE reconciliation_anomalies": f"{TABLE}_no_truncate",
}


def without_cases(conn: Connection) -> None:
    """A flag's case refers to it (ADR-0009), and that key would refuse a DELETE or a
    TRUNCATE first. It goes, in this transaction only, so the flag's own guards decide."""
    conn.execute(
        text(
            "ALTER TABLE review_case "
            "DROP CONSTRAINT fk_review_case_anomaly_id_reconciliation_anomalies"
        )
    )


@pytest.mark.parametrize("statement", MUTATIONS)
def test_flags_are_append_only_even_for_the_admin(admin_conn: Connection, statement: str) -> None:
    without_cases(admin_conn)
    flag_id = insert_flag(admin_conn, new_entry(admin_conn), RULE_FLAG)
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(text(statement), {"id": flag_id})
    assert constraint_of(caught.value) == "ledger_immutable"


@pytest.mark.parametrize("statement", MUTATIONS)
def test_without_its_trigger_a_flag_can_be_changed(admin_conn: Connection, statement: str) -> None:
    without_cases(admin_conn)
    flag_id = insert_flag(admin_conn, new_entry(admin_conn), RULE_FLAG)
    admin_conn.execute(text(f"DROP TRIGGER {MUTATIONS[statement]} ON {TABLE}"))
    admin_conn.execute(text(statement), {"id": flag_id})


LOGGED = text(
    "SELECT db_role, actor, action, before, after FROM audit_log "
    "WHERE table_name = :table_name AND row_id = :row_id ORDER BY id"
)


def audit_rows(conn: Connection, table: str, row_id: object) -> list[Any]:
    return list(conn.execute(LOGGED, {"table_name": table, "row_id": str(row_id)}))


def test_every_flag_is_audited_and_the_trigger_is_what_does_it(admin_conn: Connection) -> None:
    flag_id = insert_flag(admin_conn, new_entry(admin_conn), RULE_FLAG)
    [logged] = audit_rows(admin_conn, TABLE, flag_id)
    assert (logged.action, logged.after["rule_code"]) == ("INSERT", "DUPLICATE_PAYOUT")

    admin_conn.execute(text(f"DROP TRIGGER {TABLE}_audit ON {TABLE}"))
    unlogged = insert_flag(admin_conn, new_entry(admin_conn), RULE_FLAG)
    assert audit_rows(admin_conn, TABLE, unlogged) == []


# --- thresholds ----------------------------------------------------------------------

DEFAULTS = {
    "DUPLICATE_PAYOUT": {"window_seconds": 600},
    "VELOCITY_SPIKE": {
        "window_seconds": 3600,
        "history_seconds": 604800,
        "min_count": 5,
        "multiplier": 3.0,
    },
}
CHANGE = text(
    "UPDATE risk_rule_config SET params = CAST(:params AS jsonb) "
    "WHERE rule_code = 'DUPLICATE_PAYOUT'"
)


def test_the_migration_seeds_the_planned_starting_thresholds(admin_conn: Connection) -> None:
    rows = admin_conn.execute(text("SELECT rule_code, params FROM risk_rule_config"))
    assert {row.rule_code: row.params for row in rows} == DEFAULTS


def test_a_threshold_change_is_audited_and_the_trigger_is_what_does_it(
    admin_conn: Connection,
) -> None:
    before = len(audit_rows(admin_conn, "risk_rule_config", "DUPLICATE_PAYOUT"))
    admin_conn.execute(CHANGE, {"params": '{"window_seconds": 60}'})
    logged = audit_rows(admin_conn, "risk_rule_config", "DUPLICATE_PAYOUT")[before:]
    assert [(r.action, r.before["params"], r.after["params"]) for r in logged] == [
        ("UPDATE", {"window_seconds": 600}, {"window_seconds": 60})
    ]

    admin_conn.execute(text("DROP TRIGGER risk_rule_config_audit ON risk_rule_config"))
    admin_conn.execute(CHANGE, {"params": '{"window_seconds": 30}'})
    assert len(audit_rows(admin_conn, "risk_rule_config", "DUPLICATE_PAYOUT")) == before + 1


CONFIG_ROWS = {
    "rule_code_known": (
        "INSERT INTO risk_rule_config (rule_code, params) VALUES ('MADE_UP', '{}')"
    ),
    "params_is_object": (
        "UPDATE risk_rule_config SET params = '[600]' WHERE rule_code = 'DUPLICATE_PAYOUT'"
    ),
}


@pytest.mark.parametrize("name", CONFIG_ROWS)
def test_the_thresholds_table_refuses_a_malformed_row(admin_conn: Connection, name: str) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(text(CONFIG_ROWS[name]))
    assert constraint_of(caught.value) == f"ck_risk_rule_config_{name}"


@pytest.mark.parametrize("name", CONFIG_ROWS)
def test_without_its_constraint_a_malformed_threshold_row_gets_in(
    admin_conn: Connection, name: str
) -> None:
    admin_conn.execute(
        text(f"ALTER TABLE risk_rule_config DROP CONSTRAINT ck_risk_rule_config_{name}")
    )
    admin_conn.execute(text(CONFIG_ROWS[name]))
