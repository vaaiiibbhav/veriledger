"""The Isolation Forest (ADR-0006). It is refitted from the ledger, held in memory and
never saved, because loading a pickle can run code. Only the risk package imports
scikit-learn.

Its flags are advice about unusual payouts, not evidence of anything, and its quality is
not measured.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from statistics import quantiles
from uuid import UUID

from sklearn.ensemble import IsolationForest
from sqlalchemy import Connection, text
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
_FEATURE_SQL = (Path(__file__).with_name("features.sql")).read_text(encoding="utf-8")
_BEGINNING = datetime(1, 1, 1, tzinfo=UTC)
_SUBJECT = text(
    "SELECT l.account_id, e.posted_at FROM journal_entry e "
    "JOIN journal_line l ON l.entry_id = e.id AND l.direction = 'DEBIT' WHERE e.id = :id"
)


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


def _feature_rows(
    conn: Connection,
    *,
    since: datetime,
    until: datetime,
    most: int,
    account_id: UUID | None = None,
    entry_id: UUID | None = None,
) -> list[FeatureRow]:
    result = conn.execute(
        text(_FEATURE_SQL),
        {
            "since": since,
            "until": until,
            "most": most,
            "account_id": account_id,
            "entry_id": entry_id,
        },
    )
    return [
        FeatureRow(row.entry_id, row.posted_at, [float(getattr(row, name)) for name in FEATURES])
        for row in result
    ]


def features_of(conn: Connection, entry_id: UUID) -> FeatureRow | None:
    """One payout's features, or None if the model does not cover the entry."""
    subject = conn.execute(_SUBJECT, {"id": entry_id}).first()
    if subject is None:
        return None
    found = _feature_rows(
        conn,
        since=subject.posted_at,
        until=subject.posted_at,
        most=1,
        account_id=subject.account_id,
        entry_id=entry_id,
    )
    return found[0] if found else None


def scores_of(forest: IsolationForest, matrix: Sequence[Sequence[float]]) -> list[float]:
    """In (0, 1], and higher means more unusual: scikit-learn's score_samples is the
    negative of the score the Isolation Forest paper defines."""
    return [-float(score) for score in forest.score_samples(matrix)]


def fit(matrix: Sequence[Sequence[float]]) -> tuple[IsolationForest, float]:
    forest = IsolationForest(n_estimators=100, random_state=SEED, n_jobs=1).fit(matrix)
    percentiles = quantiles(scores_of(forest, matrix), n=100, method="inclusive")
    return forest, percentiles[THRESHOLD_PERCENTILE - 1]


def train(conn: Connection, *, until: datetime) -> FittedModel | None:
    """A model of the payouts of the 30 days before `until`, or None while there are too
    few to learn from."""
    rows = _feature_rows(conn, since=until - TRAINING_WINDOW, until=until, most=MAX_TRAINING_ROWS)
    if len(rows) < MIN_TRAINING_ROWS:
        log.info(
            "the model stays off: %s payouts to train on, needs %s", len(rows), MIN_TRAINING_ROWS
        )
        return None
    forest, threshold = fit([row.features for row in rows])
    log.info("the model was trained on %s payouts; threshold %.4f", len(rows), threshold)
    return FittedModel(forest, threshold, rows[0].posted_at, rows[-1].posted_at, len(rows))


def flag_if_unusual(conn: Connection, fitted: FittedModel, entry_id: UUID) -> bool:
    """True if this call added a model flag. An entry has at most one."""
    row = features_of(conn, entry_id)
    if row is None:
        return False
    [score] = scores_of(fitted.forest, [row.features])
    if score <= fitted.threshold:
        return False
    added = conn.execute(
        insert(Anomaly)
        .values(
            source=FlagSource.MODEL,
            anomaly_score=score,
            entry_id=entry_id,
            # Scores change with every refit, so a flag keeps all that produced its own.
            evidence={
                "features": dict(zip(FEATURES, row.features, strict=True)),
                "score": score,
                "threshold": fitted.threshold,
                "trained_from": fitted.trained_from.isoformat(),
                "trained_to": fitted.trained_to.isoformat(),
                "training_rows": fitted.rows,
                "seed": SEED,
                "versions": {name: version(name) for name in ("scikit-learn", "numpy", "scipy")},
            },
        )
        .on_conflict_do_nothing()
        .returning(Anomaly.id)
    ).first()
    if added is not None:
        log.info("entry %s flagged by the model, score %.4f", entry_id, score)
    return added is not None
