"""Domain errors with stable codes. Messages never contain database driver text."""

from sqlalchemy.exc import DBAPIError


class LedgerError(Exception):
    code = "LEDGER_ERROR"
    message = "ledger operation failed"

    def __init__(self) -> None:
        super().__init__(self.message)


class UnbalancedEntryError(LedgerError):
    code = "UNBALANCED_ENTRY"
    message = "debits and credits differ for at least one currency"


class EntryTooShortError(LedgerError):
    code = "ENTRY_TOO_SHORT"
    message = "a journal entry needs at least two lines"


class EntrySealedError(LedgerError):
    code = "ENTRY_SEALED"
    message = "lines can only be added in the transaction that created the entry"


class InsufficientFundsError(LedgerError):
    code = "INSUFFICIENT_FUNDS"
    message = "the entry would make an account balance negative"


class InvalidReversalError(LedgerError):
    code = "INVALID_REVERSAL"
    message = "a reversal must mirror an original entry that is not itself a reversal"


class AlreadyReversedError(LedgerError):
    code = "ALREADY_REVERSED"
    message = "the entry has already been reversed"


class AccountCurrencyMismatchError(LedgerError):
    code = "ACCOUNT_CURRENCY_MISMATCH"
    message = "an account does not exist or its currency differs from the line"


class DuplicateAccountCodeError(LedgerError):
    code = "DUPLICATE_ACCOUNT_CODE"
    message = "an account with this code already exists"


class IdempotencyConflictError(LedgerError):
    code = "IDEMPOTENCY_CONFLICT"
    message = "this idempotency key was already used for a different request"


class EntryNotFoundError(LedgerError):
    code = "ENTRY_NOT_FOUND"
    message = "journal entry not found"


class UnsupportedIsolationLevelError(LedgerError):
    code = "UNSUPPORTED_ISOLATION_LEVEL"
    message = "ledger postings must run at READ COMMITTED isolation"


class AmountTooLargeError(LedgerError):
    code = "AMOUNT_TOO_LARGE"
    message = "an amount may be at most 10**12 minor units"


class AccountNotFoundError(LedgerError):
    code = "ACCOUNT_NOT_FOUND"
    message = "account not found"


class DuplicateExternalRefError(LedgerError):
    code = "DUPLICATE_EXTERNAL_REF"
    message = "a payment with this external reference already exists"


class PaymentEntryMismatchError(LedgerError):
    code = "PAYMENT_ENTRY_MISMATCH"
    message = "a payment's state and its journal entry do not agree"


class IllegalPaymentTransitionError(LedgerError):
    code = "ILLEGAL_PAYMENT_TRANSITION"
    message = "a payment can only leave the accepted state, and only once"


class PaymentAlreadyPostedError(LedgerError):
    code = "PAYMENT_ALREADY_POSTED"
    message = "the payment already has a journal entry"


class NoSettlementTermsError(LedgerError):
    code = "NO_SETTLEMENT_TERMS"
    message = "the account has no settlement terms, so it takes no settlement files"


class SettlementBatchConflictError(LedgerError):
    code = "SETTLEMENT_BATCH_CONFLICT"
    message = "a different file was already imported under this batch reference"


class SettlementBatchOutOfOrderError(LedgerError):
    code = "SETTLEMENT_BATCH_OUT_OF_ORDER"
    message = "a later value date was already imported for this account"


class SettlementNotReadyError(LedgerError):
    code = "SETTLEMENT_NOT_READY"
    message = "a payment from on or before the value date is not posted yet"


class CaseNotFoundError(LedgerError):
    code = "CASE_NOT_FOUND"
    message = "case not found"


class DecisionNotFoundError(LedgerError):
    code = "DECISION_NOT_FOUND"
    message = "decision not found"


class OutcomeNotAllowedError(LedgerError):
    code = "OUTCOME_NOT_ALLOWED"
    message = "this case cannot be decided this way, or not with this payment"


class CaseDecidedError(LedgerError):
    code = "CASE_DECIDED"
    message = "the case already has a final decision"


class ProposalPendingError(LedgerError):
    code = "PROPOSAL_PENDING"
    message = "the case has a proposal waiting for approval"


class NotAProposalError(LedgerError):
    code = "NOT_A_PROPOSAL"
    message = "this decision moves no money and takes no approval"


class SecondPersonRequiredError(LedgerError):
    code = "SECOND_PERSON_REQUIRED"
    message = "a proposal must be approved or rejected by a client other than its proposer"


class ProposalAnsweredError(LedgerError):
    code = "PROPOSAL_ANSWERED"
    message = "the proposal was already approved or rejected"


class PaymentNotOpenError(LedgerError):
    code = "PAYMENT_NOT_OPEN"
    message = "the payment is no longer waiting for settlement"


class NoDifferenceAccountError(LedgerError):
    code = "NO_DIFFERENCE_ACCOUNT"
    message = "the bank account's settlement terms name no differences account"


class CaseEffectMismatchError(LedgerError):
    code = "CASE_EFFECT_MISMATCH"
    message = "an approval and the money it moved do not agree"


# Constraint names raised by the triggers and declared by the migrations.
_BY_CONSTRAINT: dict[str, type[LedgerError]] = {
    "ledger_entry_balanced": UnbalancedEntryError,
    "ledger_entry_min_lines": EntryTooShortError,
    "ledger_entry_sealed": EntrySealedError,
    "account_balance_sign": InsufficientFundsError,
    "ck_journal_line_amount_within_limit": AmountTooLargeError,
    "ck_payment_transaction_amount_within_limit": AmountTooLargeError,
    "ledger_reversal_mirror": InvalidReversalError,
    "ledger_reversal_of_reversal": InvalidReversalError,
    "ledger_reversal_same_transaction": InvalidReversalError,
    "ledger_reversal_payment": InvalidReversalError,
    "uq_journal_entry_reverses_entry_id": AlreadyReversedError,
    "fk_journal_line_account_id_account": AccountCurrencyMismatchError,
    "uq_account_code": DuplicateAccountCodeError,
    "ledger_isolation_level": UnsupportedIsolationLevelError,
    "payment_entry_agreement": PaymentEntryMismatchError,
    "payment_transition": IllegalPaymentTransitionError,
    "ix_journal_entry_transaction_id": PaymentAlreadyPostedError,
    "uq_payment_transaction_client_id": DuplicateExternalRefError,
    "fk_payment_transaction_debit_account_id_account": AccountCurrencyMismatchError,
    "fk_payment_transaction_credit_account_id_account": AccountCurrencyMismatchError,
    "settlement_isolation_level": UnsupportedIsolationLevelError,
    "settlement_batch_order": SettlementBatchOutOfOrderError,
    "uq_settlement_batch_account_id": SettlementBatchConflictError,
    "fk_case_decision_case_id_review_case": CaseNotFoundError,
    "case_outcome": OutcomeNotAllowedError,
    "ck_case_decision_payment_named": OutcomeNotAllowedError,
    "case_decided": CaseDecidedError,
    "ix_case_decision_case_id": CaseDecidedError,
    "ix_case_approval_case_id": CaseDecidedError,
    "case_open_proposal": ProposalPendingError,
    "case_approval_target": NotAProposalError,
    "case_second_person": SecondPersonRequiredError,
    "uq_case_approval_decision_id": ProposalAnsweredError,
    # One key, two requests at once: the service then replays or reports the conflict.
    "uq_case_decision_decided_by": IdempotencyConflictError,
    "uq_case_approval_approved_by": IdempotencyConflictError,
    "case_approval_effect": CaseEffectMismatchError,
    "case_isolation_level": UnsupportedIsolationLevelError,
}


def from_db_error(error: DBAPIError) -> LedgerError | None:
    """The domain error for a database failure, or None if it is not a ledger rule."""
    diag = getattr(error.orig, "diag", None)
    cls = _BY_CONSTRAINT.get(getattr(diag, "constraint_name", None) or "")
    return cls() if cls else None
