"""The Isolation Forest (ADR-0006). It is refitted from the ledger, held in memory and
never saved, because loading a pickle can run code. Only the risk package imports
scikit-learn.

Its flags are advice about unusual payouts, not evidence of anything, and its quality is
not measured.
"""

import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from statistics import quantiles
from typing import Any
from uuid import UUID

from sklearn.ensemble import IsolationForest
from sqlalchemy import Connection, Engine, TextClause, text
from sqlalchemy.dialects.postgresql import insert

from veriledger.risk.models import Anomaly, FlagSource

log = logging.getLogger(__name__)

# Pinned: the same rows, seed and library versions give the same model.
SEED = 20261129
# scikit-learn draws 256 rows for each tree. Below that the model stays off.
MIN_TRAINING_ROWS = 256
MAX_TRAINING_ROWS = 50_000
TRAINING_WINDOW = timedelta(days=30)
# A payout is flagged when its score is above this percentile of the training scores, so
# about 1 in 100 payouts that look like the training data is flagged.
THRESHOLD_PERCENTILE = 99
FEATURES = (
    "log_amount",
    "amount_z_score",
    "hour_sin",
    "hour_cos",
    "payouts_last_hour",
    "payouts_last_day",
    "log_seconds_since_previous",
    "new_counterparty",
)
# Raised whenever what a feature means changes, so that older model flags, which keep
# their feature values, stay explainable.
FEATURES_VERSION = 2
# How far back a payout's features look at the account's earlier payouts.
FEATURE_LOOKBACK = timedelta(days=30)
_HOUR, _DAY = timedelta(hours=1), timedelta(days=1)

# The payouts the model covers: INR payouts, with the account each one debits, posted
# from `read_from` to `until`; the second statement also names the account. A payout is
# taken as it was posted, reversed later or not, so that a reversal, which can come at
# any time, never changes a payout's features. Reversal entries are not payouts.
_PAYOUTS = """
SELECT e.id AS entry_id, e.posted_at, l.account_id, l.amount_minor,
       p.counterparty_ref AS counterparty
  FROM journal_line l
  JOIN journal_entry e ON e.id = l.entry_id AND e.reverses_entry_id IS NULL
  JOIN payment_transaction p ON p.id = e.transaction_id AND p.kind = 'PAYOUT'
 WHERE l.direction = 'DEBIT'
   AND l.currency = 'INR'
   AND e.posted_at >= :read_from
   AND e.posted_at <= :until
"""
ALL_PAYOUTS = text(_PAYOUTS)
ACCOUNT_PAYOUTS = text(_PAYOUTS + "   AND l.account_id = :account_id\n")
_SUBJECT = text(
    "SELECT l.account_id, e.posted_at FROM journal_entry e "
    "JOIN journal_line l ON l.entry_id = e.id AND l.direction = 'DEBIT' WHERE e.id = :id"
)


@dataclass(frozen=True)
class Payout:
    """A payout as the model reads it from the ledger."""

    entry_id: UUID
    posted_at: datetime
    account_id: UUID
    amount_minor: int
    counterparty: str


@dataclass(frozen=True)
class FeatureRow:
    entry_id: UUID
    posted_at: datetime
    features: list[float]


@dataclass(frozen=True)
class FittedModel:
    forest: IsolationForest
    threshold: float
    trained_from: datetime
    trained_to: datetime
    rows: int


def compute_features(payouts: Iterable[Payout], *, since: datetime) -> list[FeatureRow]:
    """The features of each payout posted at or after `since`, in (posted_at, entry_id)
    order. `payouts` must hold every payout of those accounts in the lookback before
    the earliest one: a feature looks only at the account's payouts before its own, in
    the lookback or shorter, never at later ones.

    One forward pass per account, so the cost grows with the number of payouts and not
    with how many fall inside each window. (SQL window frames did the same in theory,
    but PostgreSQL rereads a frame's rows from disk once they no longer fit in memory.)
    """
    by_account: defaultdict[UUID, list[Payout]] = defaultdict(list)
    for payout in payouts:
        by_account[payout.account_id].append(payout)
    found: list[FeatureRow] = []
    for rows in by_account.values():
        rows.sort(key=lambda payout: (payout.posted_at, payout.entry_id))
        found += _account_features(rows, since)
    found.sort(key=lambda row: (row.posted_at, row.entry_id))
    return found


def _account_features(rows: list[Payout], since: datetime) -> list[FeatureRow]:
    """One account's payouts, sorted by (posted_at, entry_id)."""
    # Running totals: the amounts of rows[:k] sum to totals[k], their squares to squares[k].
    totals, squares = [0], [0]
    for payout in rows:
        totals.append(totals[-1] + payout.amount_minor)
        squares.append(squares[-1] + payout.amount_minor**2)
    lookback_seconds = FEATURE_LOOKBACK.total_seconds()
    # The first row inside each span before the current instant. They only move forward.
    in_hour = in_day = in_lookback = 0
    last_paid: dict[str, datetime] = {}
    found = []
    start = 0
    while start < len(rows):
        # rows[start:end] share one instant. Payouts at the same instant are not each
        # other's history, so all of them see rows[:start] and nothing more.
        now = rows[start].posted_at
        end = start
        while end < len(rows) and rows[end].posted_at == now:
            end += 1
        in_hour = _first_at_or_after(rows, in_hour, start, now - _HOUR)
        in_day = _first_at_or_after(rows, in_day, start, now - _DAY)
        in_lookback = _first_at_or_after(rows, in_lookback, start, now - FEATURE_LOOKBACK)
        for index in range(start, end):
            payout = rows[index]
            if now < since:
                continue  # read only as history
            earlier = start - in_lookback
            total = totals[start] - totals[in_lookback]
            spread = earlier * (squares[start] - squares[in_lookback]) - total * total
            # spread is n * (sum of squares) - (sum)^2, in exact integers. It is zero
            # exactly when there are fewer than two earlier amounts or all are the same,
            # and then there is no deviation to measure by: the z-score is 0.
            z_score = (
                (earlier * payout.amount_minor - total)
                * math.sqrt((earlier - 1) / (earlier * spread))
                if spread > 0
                else 0.0
            )
            # The payout just before in (posted_at, entry_id) order, which may share the
            # instant; none, or one further back than the lookback, counts as the lookback.
            previous = rows[index - 1].posted_at if index > 0 else None
            since_previous = (
                min((now - previous).total_seconds(), lookback_seconds)
                if previous is not None
                else lookback_seconds
            )
            paid = last_paid.get(payout.counterparty)
            new_counterparty = paid is None or paid < now - FEATURE_LOOKBACK
            turn = 2 * math.pi * _seconds_into_day(now) / 86_400
            found.append(
                FeatureRow(
                    payout.entry_id,
                    now,
                    [
                        math.log(payout.amount_minor),
                        z_score,
                        math.sin(turn),
                        math.cos(turn),
                        float(start - in_hour),
                        float(start - in_day),
                        math.log1p(since_previous),
                        float(new_counterparty),
                    ],
                )
            )
        for index in range(start, end):
            last_paid[rows[index].counterparty] = now
        start = end
    return found


def _first_at_or_after(rows: list[Payout], first: int, stop: int, moment: datetime) -> int:
    """Move `first` forward, no further than `stop`, to the first row posted at or
    after `moment`."""
    while first < stop and rows[first].posted_at < moment:
        first += 1
    return first


def _seconds_into_day(moment: datetime) -> float:
    utc = moment.astimezone(UTC)
    return utc.hour * 3600 + utc.minute * 60 + utc.second + utc.microsecond / 1_000_000


def _payouts(conn: Connection, statement: TextClause, values: dict[str, object]) -> list[Payout]:
    return [Payout(*row) for row in conn.execute(statement, values)]


def training_payouts(conn: Connection, *, until: datetime) -> list[Payout]:
    """Every payout the training window's features need: the window, and the lookback
    before it."""
    read_from = until - TRAINING_WINDOW - FEATURE_LOOKBACK
    return _payouts(conn, ALL_PAYOUTS, {"read_from": read_from, "until": until})


def features_of(conn: Connection, entry_id: UUID) -> FeatureRow | None:
    """One payout's features, or None if the model does not cover the entry."""
    subject = conn.execute(_SUBJECT, {"id": entry_id}).first()
    if subject is None:
        return None
    payouts = _payouts(
        conn,
        ACCOUNT_PAYOUTS,
        {
            "account_id": subject.account_id,
            "read_from": subject.posted_at - FEATURE_LOOKBACK,
            "until": subject.posted_at,
        },
    )
    for row in compute_features(payouts, since=subject.posted_at):
        if row.entry_id == entry_id:
            return row
    return None


def scores_of(forest: IsolationForest, matrix: Sequence[Sequence[float]]) -> list[float]:
    """In (0, 1], and higher means more unusual: scikit-learn's score_samples is the
    negative of the score the Isolation Forest paper defines."""
    return [-float(score) for score in forest.score_samples(matrix)]


def fit(matrix: Sequence[Sequence[float]]) -> tuple[IsolationForest, float]:
    forest = IsolationForest(n_estimators=100, random_state=SEED, n_jobs=1).fit(matrix)
    percentiles = quantiles(scores_of(forest, matrix), n=100, method="inclusive")
    return forest, percentiles[THRESHOLD_PERCENTILE - 1]


def train(db: Engine, *, until: datetime) -> FittedModel | None:
    """A model of the payouts of the 30 days before `until`, or None while there are too
    few to learn from."""
    with db.connect() as conn:
        payouts = training_payouts(conn, until=until)
    # The connection is back in the pool before the work that needs no database, so no
    # transaction sits idle meanwhile, where the server's 15 s limit could end it.
    rows = compute_features(payouts, since=until - TRAINING_WINDOW)[-MAX_TRAINING_ROWS:]
    if len(rows) < MIN_TRAINING_ROWS:
        log.info(
            "the model stays off: %s payouts to train on, needs %s", len(rows), MIN_TRAINING_ROWS
        )
        return None
    forest, threshold = fit([row.features for row in rows])
    log.info("the model was trained on %s payouts; threshold %.4f", len(rows), threshold)
    return FittedModel(forest, threshold, rows[0].posted_at, rows[-1].posted_at, len(rows))


@dataclass(frozen=True)
class ModelFlag:
    """A model flag, scored but not yet written."""

    entry_id: UUID
    score: float
    evidence: dict[str, Any]


def score(conn: Connection, fitted: FittedModel, entry_id: UUID) -> ModelFlag | None:
    """A flag if the entry is a payout the model covers and it scores above the
    threshold. Reads only, so a caller can write its flags after this, all at once."""
    row = features_of(conn, entry_id)
    if row is None:
        return None
    [found] = scores_of(fitted.forest, [row.features])
    if found <= fitted.threshold:
        return None
    # Scores change with every refit, so a flag keeps all that produced its own.
    evidence = {
        "features": dict(zip(FEATURES, row.features, strict=True)),
        "score": found,
        "threshold": fitted.threshold,
        "trained_from": fitted.trained_from.isoformat(),
        "trained_to": fitted.trained_to.isoformat(),
        "training_rows": fitted.rows,
        "seed": SEED,
        "features_version": FEATURES_VERSION,
        "versions": {name: version(name) for name in ("scikit-learn", "numpy", "scipy")},
    }
    return ModelFlag(entry_id, found, evidence)


def record(conn: Connection, flag: ModelFlag) -> bool:
    """Write the flag. True if it is new: an entry has at most one model flag."""
    added = conn.execute(
        insert(Anomaly)
        .values(
            source=FlagSource.MODEL,
            anomaly_score=flag.score,
            entry_id=flag.entry_id,
            evidence=flag.evidence,
        )
        .on_conflict_do_nothing()
        .returning(Anomaly.id)
    ).first()
    if added is not None:
        log.info("entry %s flagged by the model, score %.4f", flag.entry_id, flag.score)
    return added is not None
