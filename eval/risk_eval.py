"""Measures the two rules and the model against payouts that a seeded generator plants
in the test database.

    uv run --env-file .env python eval/risk_eval.py --seed 2026

Labels say what the generator meant to plant. They never come from what a rule answers.
The mix includes cases the rules are expected to get wrong, so the ratios follow from
the mix: they show which planted patterns each rule catches and misses. They say
nothing about real fraud.

The model is fitted on every planted payout, the planted patterns included, as the risk
worker fits it on unlabelled payouts, and it flags a payout whose score is above the
99th percentile of those it was fitted on. So it flags about 1 in 100 payouts whatever
was planted. The patterns were built for the rules, so this compares the model with
them on their own ground.

It needs `veriledger_test` at the newest revision, which running the test suite leaves
behind. It writes to eval/runs/ only from a clean working tree, so that a run names
exactly the code that it measured.
"""

import argparse
import json
import platform
import random
import subprocess
import sys
from collections.abc import Callable, Hashable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import seeding
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text

from veriledger.config import require_database_url
from veriledger.db import make_engine
from veriledger.ledger import service
from veriledger.ledger.models import AccountType
from veriledger.risk import engine, model
from veriledger.risk.models import RuleCode

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "eval" / "runs"
# Every planted time is relative to this, so nothing depends on when the run happens.
ANCHOR = datetime(2026, 1, 20, 12, tzinfo=UTC)
MINUTE, HOUR, DAY = 60, 3600, 86_400
MEANING = (
    "Whether the rules and the model find the patterns this generator planted among its "
    "own traffic, including patterns the rules are expected to miss or to flag wrongly. "
    "The ratios follow from that mix. The patterns were built for the rules, and the "
    "model flags about 1 in 100 payouts by design. This is not a measure of how either "
    "would do on real payments."
)
# Wide enough for every planted payout, and the lookback before the earliest.
PLANTED_FROM, PLANTED_TO = ANCHOR - timedelta(days=30), ANCHOR + timedelta(days=30)


@dataclass(frozen=True)
class Planned:
    offset: float  # seconds from the anchor
    amount: int
    counterparty: str
    reversed: bool = False


@dataclass(frozen=True)
class Case:
    """One account's payouts, and what the generator meant by them."""

    kind: str
    payouts: tuple[Planned, ...]
    repeats: frozenset[int] = frozenset()  # the payouts planted as duplicates
    spike: bool = False  # planted as a velocity spike


def _amount(chance: random.Random) -> int:
    return chance.randint(10_000, 5_000_000)


def _one(chance: random.Random, offset: float) -> Planned:
    return Planned(offset, _amount(chance), f"cp-{chance.randint(1, 8)}")


def _quiet_week(chance: random.Random, count: int) -> list[Planned]:
    """Ordinary payouts scattered over the week that ends two hours before the event."""
    return [_one(chance, -chance.uniform(2 * HOUR, 7 * DAY)) for _ in range(count)]


def _steady(chance: random.Random, every: int, jitter: int, until: int) -> list[Planned]:
    """A busy account: a payout about every `every` seconds, from a week before the
    event up to `until` seconds into it."""
    return [
        _one(chance, offset + chance.uniform(-jitter, jitter))
        for offset in range(-7 * DAY, until, every)
    ]


def _within(chance: random.Random, count: int, seconds: int) -> list[Planned]:
    return [_one(chance, chance.uniform(0, seconds)) for _ in range(count)]


def _evenly(chance: random.Random, count: int, low: int, high: int) -> list[Planned]:
    """`count` payouts, each `low` to `high` seconds after the one before."""
    offsets, at = [], 0.0
    for _ in range(count):
        offsets.append(at)
        at += chance.uniform(low, high)
    return [_one(chance, offset) for offset in offsets]


def _pair(
    chance: random.Random,
    kind: str,
    gap: tuple[int, int],
    *,
    planted: bool,
    change: Callable[[Planned], Planned] = lambda second: second,
    first_reversed: bool = False,
) -> Case:
    """A quiet account that pays someone, and then the same again `gap` seconds later."""
    history = _quiet_week(chance, chance.randint(3, 10))
    first = Planned(0, _amount(chance), "cp-pair", reversed=first_reversed)
    second = change(Planned(chance.uniform(*gap), first.amount, first.counterparty))
    payouts = (*history, first, second)
    repeats = frozenset({len(payouts) - 1}) if planted else frozenset()
    return Case(kind, payouts, repeats=repeats)


def _ordinary(chance: random.Random, kind: str) -> Case:
    count = chance.randint(5, 30)
    return Case(kind, tuple(_one(chance, -chance.uniform(0, 14 * DAY)) for _ in range(count)))


def _double(chance: random.Random, kind: str) -> Case:
    return _pair(chance, kind, (1, 8 * MINUTE), planted=True)


def _delayed(chance: random.Random, kind: str) -> Case:
    return _pair(chance, kind, (11 * MINUTE, HOUR), planted=True)


def _one_off(chance: random.Random, kind: str) -> Case:
    return _pair(
        chance,
        kind,
        (1, 8 * MINUTE),
        planted=False,
        change=lambda p: Planned(p.offset, p.amount + 1, p.counterparty),
    )


def _other_payee(chance: random.Random, kind: str) -> Case:
    return _pair(
        chance,
        kind,
        (1, 8 * MINUTE),
        planted=False,
        change=lambda p: Planned(p.offset, p.amount, "cp-other"),
    )


def _weekly(chance: random.Random, kind: str) -> Case:
    return _pair(chance, kind, (7 * DAY - HOUR, 7 * DAY + HOUR), planted=False)


def _retried(chance: random.Random, kind: str) -> Case:
    return _pair(chance, kind, (2 * MINUTE, 8 * MINUTE), planted=False, first_reversed=True)


def _repeat_order(chance: random.Random, kind: str) -> Case:
    return _pair(chance, kind, (MINUTE, 8 * MINUTE), planted=False)


def _takeover(chance: random.Random, kind: str) -> Case:
    history = _quiet_week(chance, chance.randint(0, 10))
    burst = _within(chance, chance.randint(6, 12), 50 * MINUTE)
    return Case(kind, (*history, *burst), spike=True)


def _busy_burst(chance: random.Random, kind: str) -> Case:
    history = _steady(chance, HOUR, 10 * MINUTE, until=0)
    burst = _within(chance, chance.randint(10, 15), 50 * MINUTE)
    return Case(kind, (*history, *burst), spike=True)


def _new_account_fraud(chance: random.Random, kind: str) -> Case:
    return Case(kind, tuple(_within(chance, chance.randint(6, 10), 50 * MINUTE)), spike=True)


def _new_merchant(chance: random.Random, kind: str) -> Case:
    """Looks exactly like fraud from a new account. No rule can tell them apart."""
    return Case(kind, tuple(_within(chance, chance.randint(5, 8), 55 * MINUTE)))


def _slow_drain(chance: random.Random, kind: str) -> Case:
    history = _quiet_week(chance, 5)
    drain = _evenly(chance, 8, 21 * MINUTE, 25 * MINUTE)
    return Case(kind, (*history, *drain), spike=True)


def _four(chance: random.Random, kind: str) -> Case:
    history = _quiet_week(chance, 10)
    return Case(kind, (*history, *_within(chance, 4, 50 * MINUTE)))


def _five_spread(chance: random.Random, kind: str) -> Case:
    history = _quiet_week(chance, 10)
    return Case(kind, (*history, *_evenly(chance, 5, 22 * MINUTE, 23 * MINUTE)))


def _busy_ordinary(chance: random.Random, kind: str) -> Case:
    """About three an hour all week, and four more in one hour: well past the minimum
    count, but under three times this account's own rate."""
    history = _steady(chance, 20 * MINUTE, 2 * MINUTE, until=HOUR)
    return Case(kind, (*history, *_within(chance, 4, 50 * MINUTE)))


def _burst_with_reversal(chance: random.Random, kind: str) -> Case:
    burst = _within(chance, 5, 50 * MINUTE)
    first = burst[0]
    burst[0] = Planned(first.offset, first.amount, first.counterparty, reversed=True)
    return Case(kind, tuple(burst))


# kind -> how many accounts of it, and how one is planted
MIX: dict[str, tuple[int, Callable[[random.Random, str], Case]]] = {
    "ordinary account": (20, _ordinary),
    "double submission": (20, _double),
    "delayed resubmission": (4, _delayed),
    "amount one paisa off": (10, _one_off),
    "same amount, other counterparty": (10, _other_payee),
    "same payment a week later": (10, _weekly),
    "sent again after a reversal": (10, _retried),
    "legitimate repeat order": (5, _repeat_order),
    "takeover burst": (15, _takeover),
    "burst on a busy account": (5, _busy_burst),
    "fraud burst from a new account": (5, _new_account_fraud),
    "new merchant's first day": (5, _new_merchant),
    "slow drain": (4, _slow_drain),
    "four in an hour": (10, _four),
    "five over ninety minutes": (10, _five_spread),
    "busy account's ordinary hour": (5, _busy_ordinary),
    "five with one reversed": (5, _burst_with_reversal),
}


def generate(seed: int) -> list[Case]:
    chance = random.Random(seed)  # noqa: S311  (reproducible test data, not a secret)
    return [plant(chance, kind) for kind, (count, plant) in MIX.items() for _ in range(count)]


def score(positives: AbstractSet[Hashable], flagged: AbstractSet[Hashable]) -> dict[str, Any]:
    tp, fp, fn = len(positives & flagged), len(flagged - positives), len(positives - flagged)
    return {
        "positives": len(positives),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / (tp + fn), 4) if tp + fn else None,
    }


def _new_account(app_engine: Engine) -> UUID:
    return service.open_account(
        app_engine,
        code=f"EVAL-{uuid4()}",
        name="Evaluation account",
        account_type=AccountType.LIABILITY,
        currency="INR",
        allow_negative=True,  # the history is not funded
        actor="risk-eval",
    )


def _plant(admin_engine: Engine, app_engine: Engine, cases: Sequence[Case]) -> list[list[UUID]]:
    """Seed every case on accounts of its own. Returns each case's entry ids."""
    # A wallet to pay out of, and where the money goes.
    pairs = [(_new_account(app_engine), _new_account(app_engine)) for _ in cases]
    with seeding.seeding(admin_engine) as conn:
        planted = []
        for case, (wallet, sink) in zip(cases, pairs, strict=True):
            payouts = [
                seeding.Payout(
                    wallet,
                    sink,
                    ANCHOR + timedelta(seconds=p.offset),
                    amount_minor=p.amount,
                    counterparty=p.counterparty,
                )
                for p in case.payouts
            ]
            entries = seeding.plant(conn, payouts)
            for entry, planned in zip(entries, case.payouts, strict=True):
                if planned.reversed:
                    when = ANCHOR + timedelta(seconds=planned.offset + 30)
                    seeding.reverse(conn, entry, when)
            planted.append(entries)
    return planted


def run_cases(admin_engine: Engine, app_engine: Engine, cases: Sequence[Case]) -> dict[str, Any]:
    """Plant the cases, ask both rules about every payout, and count."""
    planted = _plant(admin_engine, app_engine, cases)
    # A bulk load leaves the planner's statistics behind, which made a run of this
    # size several times slower. Autovacuum keeps up with a ledger that grows normally.
    with admin_engine.begin() as conn:
        conn.execute(text("ANALYZE journal_entry, journal_line, payment_transaction"))
    account_of = {entry: n for n, entries in enumerate(planted) for entry in entries}
    flagged: dict[RuleCode, set[UUID]] = {code: set() for code in RuleCode}
    with app_engine.connect() as conn:
        params = {code: engine.load_params(conn, code) for code in RuleCode}
        for entry in account_of:
            for code in RuleCode:
                for match in engine.matches(conn, code, params[code], entry):
                    flagged[code].add(match.entry_id)

    by_model = _model_flags(app_engine, set(account_of))
    model_flagged = by_model or set()
    repeats = {planted[n][i] for n, case in enumerate(cases) for i in case.repeats}
    spikes = {n for n, case in enumerate(cases) if case.spike}
    spiking = {account_of[entry] for entry in flagged[RuleCode.VELOCITY_SPIKE]}
    duplicates = flagged[RuleCode.DUPLICATE_PAYOUT]
    by_rules = duplicates | flagged[RuleCode.VELOCITY_SPIKE]
    by_kind = []
    for kind in dict.fromkeys(case.kind for case in cases):
        numbers = [n for n, case in enumerate(cases) if case.kind == kind]
        entries = {entry for n in numbers for entry in planted[n]}
        by_kind.append(
            {
                "kind": kind,
                "accounts": len(numbers),
                "payouts": len(entries),
                "planted_repeats": len(repeats & entries),
                "payouts_flagged_as_repeats": len(duplicates & entries),
                "planted_spikes": len(spikes & set(numbers)),
                "accounts_flagged_for_velocity": len(spiking & set(numbers)),
                "payouts_flagged_by_model": len(model_flagged & entries),
            }
        )
    # rule -> what is counted, what was planted and what was flagged
    units: dict[RuleCode, tuple[str, AbstractSet[Hashable], AbstractSet[Hashable]]] = {
        RuleCode.DUPLICATE_PAYOUT: ("payout", repeats, duplicates),
        RuleCode.VELOCITY_SPIKE: ("account", spikes, spiking),
    }
    return {
        "rules": {
            code.value: {
                "version": engine.RULES[code].version,
                "params": asdict(params[code]),
                "counted_per": unit,
                **score(positives, found),
            }
            for code, (unit, positives, found) in units.items()
        },
        "model": None
        if by_model is None
        else {
            "threshold_percentile": model.THRESHOLD_PERCENTILE,
            "training_rows": len(account_of),
            "flagged_payouts": len(model_flagged),
            "against_planted_repeats": {"counted_per": "payout", **score(repeats, model_flagged)},
            "against_planted_spikes": {
                "counted_per": "account",
                **score(spikes, {account_of[entry] for entry in model_flagged}),
            },
            "overlap": {
                "model_and_a_rule": len(model_flagged & by_rules),
                "model_only": len(model_flagged - by_rules),
                "rules_only": len(by_rules - model_flagged),
            },
        },
        "dataset": {"accounts": len(cases), "payouts": len(account_of)},
        "cases": by_kind,
    }


def _model_flags(app_engine: Engine, entries: AbstractSet[UUID]) -> set[UUID] | None:
    """The payouts the model flags, fitted and scored on these, with the risk worker's own
    features and fit. None, as in the worker, when there are too few to learn from."""
    with app_engine.connect() as conn:
        rows = conn.execute(
            model.ALL_PAYOUTS,
            {"read_from": PLANTED_FROM - model.FEATURE_LOOKBACK, "until": PLANTED_TO},
        )
        # Every case has accounts of its own, so this keeps whole accounts.
        payouts = [model.Payout(*row) for row in rows if row.entry_id in entries]
    features = model.compute_features(payouts, since=PLANTED_FROM)
    if len(features) < model.MIN_TRAINING_ROWS:
        return None
    matrix = [row.features for row in features]
    forest, threshold = model.fit(matrix)
    scores = model.scores_of(forest, matrix)
    return {row.entry_id for row, found in zip(features, scores, strict=True) if found > threshold}


def _git(*args: str) -> str:
    return subprocess.run(  # noqa: S603  (git, with arguments from this file)
        ["git", *args],  # noqa: S607  (whichever git is on PATH)
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure the risk rules and the model on planted payouts."
    )
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true", help="print the report, write no file")
    args = parser.parse_args(argv)
    if not args.dry_run and _git("status", "--porcelain"):
        sys.stderr.write("commit first: a run has to name the code that it measured\n")
        return 1

    admin_engine, app_engine = (
        make_engine(require_database_url(name).set(database=seeding.TEST_DATABASE))
        for name in ("VERILEDGER_MIGRATIONS_DATABASE_URL", "VERILEDGER_DATABASE_URL")
    )
    try:
        return _evaluate(admin_engine, app_engine, args.seed, write=not args.dry_run)
    finally:
        admin_engine.dispose()
        app_engine.dispose()


def _evaluate(admin_engine: Engine, app_engine: Engine, seed: int, *, write: bool) -> int:
    head = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_current_head()
    with admin_engine.connect() as conn:  # the app role cannot read the revision
        at_revision = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        server = conn.execute(text("SHOW server_version")).scalar_one()
    if at_revision != head:
        sys.stderr.write(f"{seeding.TEST_DATABASE} is at {at_revision}, not {head}\n")
        return 1

    commit = _git("rev-parse", "HEAD")
    report = {
        "what_this_measures": MEANING,
        "run": {
            "seed": seed,
            "git_commit": commit,
            "date": datetime.now(UTC).date().isoformat(),
            "python": platform.python_version(),
            "postgresql": server,
        },
        "thresholds": "As loaded from risk_rule_config. Nothing was tuned on any seed.",
        **run_cases(admin_engine, app_engine, generate(seed)),
    }
    written = json.dumps(report, indent=2) + "\n"
    sys.stdout.write(written)
    if write:
        RUNS.mkdir(exist_ok=True)
        path = RUNS / f"risk-seed{seed}-{commit[:7]}.json"
        with path.open("x", encoding="utf-8", newline="\n") as file:  # never overwrite
            file.write(written)
        sys.stderr.write(f"wrote {path.as_posix()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
