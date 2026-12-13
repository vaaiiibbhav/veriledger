import pytest
from sqlalchemy.exc import DBAPIError

from veriledger.ledger import errors


class _Diag:
    def __init__(self, constraint_name: str | None) -> None:
        self.constraint_name = constraint_name


class _DriverError(Exception):
    def __init__(self, constraint_name: str | None) -> None:
        super().__init__("SECRET driver text")
        self.diag = _Diag(constraint_name)


def _db_error(constraint_name: str | None) -> DBAPIError:
    return DBAPIError("SELECT 1", None, _DriverError(constraint_name))


@pytest.mark.parametrize(
    ("constraint", "code"),
    [
        ("ledger_entry_balanced", "UNBALANCED_ENTRY"),
        ("ledger_entry_min_lines", "ENTRY_TOO_SHORT"),
        ("ledger_entry_sealed", "ENTRY_SEALED"),
        ("account_balance_sign", "INSUFFICIENT_FUNDS"),
        ("ledger_reversal_mirror", "INVALID_REVERSAL"),
        ("ledger_reversal_of_reversal", "INVALID_REVERSAL"),
        ("ledger_reversal_same_transaction", "INVALID_REVERSAL"),
        ("ledger_reversal_payment", "INVALID_REVERSAL"),
        ("ck_journal_line_amount_within_limit", "AMOUNT_TOO_LARGE"),
        ("ck_payment_transaction_amount_within_limit", "AMOUNT_TOO_LARGE"),
        ("uq_journal_entry_reverses_entry_id", "ALREADY_REVERSED"),
        ("fk_journal_line_account_id_account", "ACCOUNT_CURRENCY_MISMATCH"),
        ("uq_account_code", "DUPLICATE_ACCOUNT_CODE"),
        ("ledger_isolation_level", "UNSUPPORTED_ISOLATION_LEVEL"),
        ("payment_entry_agreement", "PAYMENT_ENTRY_MISMATCH"),
        ("payment_transition", "ILLEGAL_PAYMENT_TRANSITION"),
        ("ix_journal_entry_transaction_id", "PAYMENT_ALREADY_POSTED"),
        ("uq_payment_transaction_client_id", "DUPLICATE_EXTERNAL_REF"),
        ("fk_payment_transaction_debit_account_id_account", "ACCOUNT_CURRENCY_MISMATCH"),
        ("fk_payment_transaction_credit_account_id_account", "ACCOUNT_CURRENCY_MISMATCH"),
        ("settlement_isolation_level", "UNSUPPORTED_ISOLATION_LEVEL"),
        ("settlement_batch_order", "SETTLEMENT_BATCH_OUT_OF_ORDER"),
        ("uq_settlement_batch_account_id", "SETTLEMENT_BATCH_CONFLICT"),
        ("fk_case_decision_case_id_review_case", "CASE_NOT_FOUND"),
        ("case_outcome", "OUTCOME_NOT_ALLOWED"),
        ("ck_case_decision_payment_named", "OUTCOME_NOT_ALLOWED"),
        ("uq_case_decision_decided_by", "IDEMPOTENCY_CONFLICT"),
        ("uq_case_approval_approved_by", "IDEMPOTENCY_CONFLICT"),
        ("case_decided", "CASE_DECIDED"),
        ("ix_case_decision_case_id", "CASE_DECIDED"),
        ("ix_case_approval_case_id", "CASE_DECIDED"),
        ("case_open_proposal", "PROPOSAL_PENDING"),
        ("case_approval_target", "NOT_A_PROPOSAL"),
        ("case_second_person", "SECOND_PERSON_REQUIRED"),
        ("uq_case_approval_decision_id", "PROPOSAL_ANSWERED"),
        ("case_approval_effect", "CASE_EFFECT_MISMATCH"),
        ("case_isolation_level", "UNSUPPORTED_ISOLATION_LEVEL"),
    ],
)
def test_constraint_names_map_to_stable_codes(constraint: str, code: str) -> None:
    mapped = errors.from_db_error(_db_error(constraint))
    assert mapped is not None
    assert mapped.code == code
    assert "SECRET" not in str(mapped)


@pytest.mark.parametrize("constraint", ["something_else", None])
def test_unknown_database_errors_are_not_swallowed(constraint: str | None) -> None:
    assert errors.from_db_error(_db_error(constraint)) is None
