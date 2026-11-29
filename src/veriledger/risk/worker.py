"""What the risk worker does with a posted entry. It reads the ledger and writes flags.
A rule that fails fails the event, which is retried and then dead-lettered. No payment
changes either way."""

from uuid import UUID

from sqlalchemy import Connection

from veriledger.audit import set_actor
from veriledger.events.consumer import Subscription
from veriledger.events.models import Topic
from veriledger.risk import engine

SYSTEM_ACTOR = "system:risk"


def evaluate_entry(conn: Connection, entry_id: UUID) -> None:
    set_actor(conn, SYSTEM_ACTOR)  # before the first write, which is audited
    engine.evaluate(conn, entry_id)


# No business rejections, and nothing to undo when an event is given up on.
RISK = Subscription(topic=Topic.RISK_EVALUATE, handle=evaluate_entry)
