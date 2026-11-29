"""What the risk worker does with a posted entry. It reads the ledger and writes flags,
the rules' first and then the model's. A rule that fails fails the event, which is
retried and then dead-lettered. A model that fails costs only its own flag. No payment
changes either way."""

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Connection, Engine

from veriledger.audit import set_actor
from veriledger.events.consumer import Subscription, describe
from veriledger.events.models import Topic
from veriledger.risk import engine, model

log = logging.getLogger(__name__)

SYSTEM_ACTOR = "system:risk"


class RiskHandler:
    """Handles one posted entry, with whatever model the worker has at the time."""

    def __init__(self) -> None:
        self.model: model.FittedModel | None = None

    def __call__(self, conn: Connection, entry_id: UUID) -> None:
        set_actor(conn, SYSTEM_ACTOR)  # before the first write, which is audited
        engine.evaluate(conn, entry_id)
        if self.model is None:
            return
        try:
            # A savepoint: if scoring breaks the transaction, only the score is lost.
            with conn.begin_nested():
                model.flag_if_unusual(conn, self.model, entry_id)
        except Exception as error:  # advice about a posted payment: never worth a retry
            log.error(
                "entry %s was not scored by the model; its rule flags are kept:\n%s",
                entry_id,
                describe(error),
            )

    def retrain(self, db: Engine, *, until: datetime | None = None) -> bool:
        """Fit a new model from the ledger. If that fails, say so and keep the old one."""
        try:
            with db.connect() as conn:
                self.model = model.train(conn, until=until or datetime.now(UTC))
        except Exception as error:  # the rules run with or without a model
            log.error("the model could not be trained:\n%s", describe(error))
            return False
        return True

    def subscription(self) -> Subscription:
        # No business rejections, and nothing to undo when an event is given up on.
        return Subscription(topic=Topic.RISK_EVALUATE, handle=self)
