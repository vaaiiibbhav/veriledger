"""advisory risk flags and rule thresholds

Invariants added:
- a flag is a rule's (a code and a version, no score) or the model's (a score in
  (0, 1], no code), never a mix;
- an entry has at most one flag for each rule and at most one model flag, so a
  redelivered event cannot flag it twice;
- flags are append-only. The app role can read and add them, and cannot set their id or
  their time;
- the app role can read the thresholds and never write them;
- every insert, update and delete of a flag or a threshold is audited.

The seeded thresholds are starting values, not tuned. They go in before the audit
trigger exists, so this file is their record.

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KNOWN_RULES = "rule_code IN ('DUPLICATE_PAYOUT', 'VELOCITY_SPIKE')"
ONE_KIND = (
    "(source = 'RULE' AND rule_code IS NOT NULL AND rule_version IS NOT NULL "
    "AND anomaly_score IS NULL) OR (source = 'MODEL' AND rule_code IS NULL "
    "AND rule_version IS NULL AND anomaly_score IS NOT NULL)"
)

DEFAULT_THRESHOLDS = {
    "DUPLICATE_PAYOUT": {"window_seconds": 600},
    "VELOCITY_SPIKE": {
        "window_seconds": 3600,
        "history_seconds": 604800,
        "min_count": 5,
        "multiplier": 3.0,
    },
}

APP_INSERTS = "source, rule_code, rule_version, anomaly_score, entry_id, related_entry_id, evidence"


def _allow_data_loss() -> bool:
    return context.get_x_argument(as_dictionary=True).get("allow_data_loss") == "true"


def _refuse_data_loss(table: str) -> None:
    # Lock first, so that no row can be committed between this check and the drop.
    # `table` is a literal from this file, never input.
    op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    query = f"SELECT EXISTS (SELECT 1 FROM {table})"  # noqa: S608
    if op.get_bind().exec_driver_sql(query).scalar() and not _allow_data_loss():
        raise RuntimeError(f"{table} has rows; rerun with -x allow_data_loss=true to drop it")


def _refuse_dropping_changed_thresholds() -> None:
    """The seeded rows come back on the next upgrade. Anything else was someone's work."""
    op.execute("LOCK TABLE risk_rule_config IN ACCESS EXCLUSIVE MODE")
    rows = op.get_bind().exec_driver_sql("SELECT rule_code, params FROM risk_rule_config")
    changed = {row.rule_code: row.params for row in rows} != DEFAULT_THRESHOLDS
    if changed and not _allow_data_loss():
        raise RuntimeError(
            "risk_rule_config has changed thresholds; "
            "rerun with -x allow_data_loss=true to drop them"
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # the foreign keys lock journal_entry
    config = op.create_table(
        "risk_rule_config",
        sa.Column("rule_code", sa.Text(), nullable=False),
        sa.Column("params", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(KNOWN_RULES, name=op.f("ck_risk_rule_config_rule_code_known")),
        sa.CheckConstraint(
            "jsonb_typeof(params) = 'object'", name=op.f("ck_risk_rule_config_params_is_object")
        ),
        sa.PrimaryKeyConstraint("rule_code", name=op.f("pk_risk_rule_config")),
    )
    op.bulk_insert(
        config,
        [{"rule_code": code, "params": params} for code, params in DEFAULT_THRESHOLDS.items()],
    )
    op.create_table(
        "reconciliation_anomalies",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("rule_code", sa.Text(), nullable=True),
        sa.Column("rule_version", sa.Integer(), nullable=True),
        sa.Column("anomaly_score", sa.Double(), nullable=True),
        sa.Column("entry_id", sa.Uuid(), nullable=False),
        sa.Column("related_entry_id", sa.Uuid(), nullable=True),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column(
            "detected_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(ONE_KIND, name=op.f("ck_reconciliation_anomalies_one_kind")),
        sa.CheckConstraint(KNOWN_RULES, name=op.f("ck_reconciliation_anomalies_rule_code_known")),
        sa.CheckConstraint(
            "rule_version > 0", name=op.f("ck_reconciliation_anomalies_rule_version_positive")
        ),
        sa.CheckConstraint(
            "anomaly_score > 0 AND anomaly_score <= 1",
            name=op.f("ck_reconciliation_anomalies_score_in_range"),
        ),
        sa.CheckConstraint(
            "related_entry_id <> entry_id",
            name=op.f("ck_reconciliation_anomalies_related_differs"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence) = 'object'",
            name=op.f("ck_reconciliation_anomalies_evidence_is_object"),
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"],
            ["journal_entry.id"],
            name=op.f("fk_reconciliation_anomalies_entry_id_journal_entry"),
        ),
        sa.ForeignKeyConstraint(
            ["related_entry_id"],
            ["journal_entry.id"],
            name=op.f("fk_reconciliation_anomalies_related_entry_id_journal_entry"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reconciliation_anomalies")),
        sa.UniqueConstraint(
            "rule_code", "entry_id", name=op.f("uq_reconciliation_anomalies_rule_code")
        ),
    )
    op.create_index(
        op.f("ix_reconciliation_anomalies_entry_id"),
        "reconciliation_anomalies",
        ["entry_id"],
        unique=True,
        postgresql_where=sa.text("source = 'MODEL'"),
    )

    op.execute(
        "CREATE TRIGGER reconciliation_anomalies_immutable BEFORE UPDATE OR DELETE "
        "ON reconciliation_anomalies FOR EACH ROW EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    op.execute(
        "CREATE TRIGGER reconciliation_anomalies_no_truncate BEFORE TRUNCATE "
        "ON reconciliation_anomalies FOR EACH STATEMENT EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    for table, key in (("reconciliation_anomalies", "id"), ("risk_rule_config", "rule_code")):
        op.execute(
            f"CREATE TRIGGER {table}_audit AFTER INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION audit_row_change('{key}')"
        )
    op.execute("GRANT SELECT ON reconciliation_anomalies, risk_rule_config TO veriledger_app")
    op.execute(f"GRANT INSERT ({APP_INSERTS}) ON reconciliation_anomalies TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("reconciliation_anomalies")
    _refuse_dropping_changed_thresholds()
    op.drop_table("reconciliation_anomalies")  # its triggers and grants go with it
    op.drop_table("risk_rule_config")
