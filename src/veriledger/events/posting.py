"""Posting an accepted payment. The state change, the journal entry, its idempotency
claim and the closing of the event commit together.

A redelivery is stopped three times over: the consumer sees the event is processed,
only an ACCEPTED payment is started, and a payment has at most one original entry.
"""

import logging
from uuid import UUID

from sqlalchemy import Connection, text

from veriledger.audit import set_actor
from veriledger.events.consumer import Subscription
from veriledger.events.models import Topic
from veriledger.ledger import errors
from veriledger.ledger.money import Money
from veriledger.ledger.service import credit, debit, post_entry_in

log = logging.getLogger(__name__)

SYSTEM_CLIENT = "system:posting"  # API keys cannot use the `system:` prefix

# The row lock this takes also makes a second poster wait, then match nothing. A payment
# that touches a bank's account waits for the bank's file; any other is settled once it
# is posted (ADR-0008).
START_POSTING = text(
    "UPDATE payment_transaction SET state = CASE WHEN EXISTS ("
    "  SELECT 1 FROM account WHERE settles_externally"
    "   AND id IN (payment_transaction.debit_account_id, payment_transaction.credit_account_id)"
    ") THEN 'AWAITING_SETTLEMENT'::payment_state ELSE 'SETTLED'::payment_state END "
    "WHERE id = :id AND state = 'ACCEPTED' "
    "RETURNING debit_account_id, credit_account_id, currency, amount_minor, description, actor"
)
CLOSE_PAYMENT = text(
    "UPDATE payment_transaction SET state = :state, error_code = :code "
    "WHERE id = :id AND state = 'ACCEPTED'"
)


def post_payment(conn: Connection, payment_id: UUID) -> None:
    set_actor(conn, SYSTEM_CLIENT)  # before the first write, which is audited
    payment = conn.execute(START_POSTING, {"id": payment_id}).first()
    if payment is None:
        log.info("payment %s has already left ACCEPTED", payment_id)
        return
    money = Money(payment.amount_minor, payment.currency)
    post_entry_in(
        conn,
        client_id=SYSTEM_CLIENT,
        idempotency_key=str(payment_id),
        actor=payment.actor,  # whoever asked for the money to move
        description=payment.description,
        lines=[debit(payment.debit_account_id, money), credit(payment.credit_account_id, money)],
        transaction_id=payment_id,
    )


def _close(conn: Connection, payment_id: UUID, state: str, code: str) -> None:
    set_actor(conn, SYSTEM_CLIENT)
    conn.execute(CLOSE_PAYMENT, {"id": payment_id, "state": state, "code": code})


def reject_payment(conn: Connection, payment_id: UUID, code: str) -> None:
    _close(conn, payment_id, "REJECTED", code)


def fail_payment(conn: Connection, payment_id: UUID) -> None:
    _close(conn, payment_id, "FAILED", "PROCESSING_FAILED")


POSTING = Subscription(
    topic=Topic.TXN_ACCEPTED,
    handle=post_payment,
    rejects=(errors.InsufficientFundsError,),
    on_reject=reject_payment,
    on_dead_letter=fail_payment,
)
