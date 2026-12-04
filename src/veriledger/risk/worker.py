"""What the risk worker does with a posted entry. It reads the ledger and writes flags,
the rules' first and then the model's. A rule that fails fails the event, which is
retried and then dead-lettered. A model that fails costs only its own flag. No payment
changes either way."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypeVar
from uuid import UUID

from sqlalchemy import Connection, Engine

from veriledger.audit import set_actor
from veriledger.events.consumer import Subscription, describe
from veriledger.events.models import Topic
from veriledger.risk import engine, model

log = logging.getLogger(__name__)

SYSTEM_ACTOR = "system:risk"
T = TypeVar("T")


class RiskHandler:
    """Handles one posted entry, with whatever model the worker has at the time."""

    def __init__(self) -> None:
        self.model: model.FittedModel | None = None

    def __call__(self, conn: Connection, entry_id: UUID) -> None:
        set_actor(conn, SYSTEM_ACTOR)  # before the first write, which is audited
        # Everything slow first, and only reads. A flag written but not committed makes
        # any other worker that writes it wait, so the writes come last, all together,
        # just before the commit.
        rule_flags = engine.find(conn, entry_id)
        model_flag = self._score(conn, entry_id)
        engine.record(conn, rule_flags)
        if model_flag is not None:
            self._guarded(conn, entry_id, lambda: model.record(conn, model_flag))

    def _score(self, conn: Connection, entry_id: UUID) -> model.ModelFlag | None:
        if self.model is None:
            return None
        fitted = self.model
        return self._guarded(conn, entry_id, lambda: model.score(conn, fitted, entry_id))

    @staticmethod
    def _guarded(conn: Connection, entry_id: UUID, step: Callable[[], T]) -> T | None:
        """Run a model step in a savepoint: if it fails, even by breaking the
        transaction, only the model's flag is lost."""
        try:
            with conn.begin_nested():
                return step()
        except Exception as error:  # advice about a posted payment: never worth a retry
            log.error(
                "entry %s was not scored by the model; its rule flags are kept:\n%s",
                entry_id,
                describe(error),
            )
            return None

    def retrain(self, db: Engine, *, until: datetime | None = None) -> bool:
        """Fit a new model from the ledger. If that fails, say so and keep the old one."""
        try:
            self.model = model.train(db, until=until or datetime.now(UTC))
        except Exception as error:  # the rules run with or without a model
            log.error("the model could not be trained:\n%s", describe(error))
            return False
        return True

    def subscription(self) -> Subscription:
        # No business rejections, and nothing to undo when an event is given up on.
        return Subscription(topic=Topic.RISK_EVALUATE, handle=self)
