"""Random sequences of ledger operations, checked against an independent in-memory model.

Everything commits for real. History is append-only, so nothing is cleaned up: each
example opens its own accounts, and every check is limited to those accounts.

Budget: VERILEDGER_PROPERTY_PROFILE=ci runs up to 200 examples of 50 steps; the default
is a quick local run.
"""

import os
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID, uuid4

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from sqlalchemy import Engine, text

from veriledger.ledger import errors, service
from veriledger.ledger.models import AccountType, Direction
from veriledger.ledger.money import MAX_AMOUNT_MINOR, Money
from veriledger.ledger.service import LineSpec, PostResult

BUDGETS = {"dev": (20, 30), "ci": (200, 50)}  # (examples, steps per example)
CURRENCIES = ("INR", "USD")
MAX_ACCOUNTS = 6  # few accounts, so that operations collide on them
DEBIT_NORMAL = {AccountType.ASSET, AccountType.EXPENSE}
OPPOSITE = {Direction.DEBIT: Direction.CREDIT, Direction.CREDIT: Direction.DEBIT}


@dataclass
class ModelAccount:
    type: AccountType
    currency: str
    allow_negative: bool
    balance: int = 0


@dataclass
class ModelEntry:
    lines: tuple[LineSpec, ...]
    is_reversal: bool
    reversed: bool = False


@dataclass
class Accepted:
    """A request that succeeded, kept so that it can be retried."""

    key: str
    entry_id: UUID
    retry: Callable[[], PostResult]
    lines: tuple[LineSpec, ...]


# The largest amount leaves room for post_unbalanced's excess, which must test balance.
amounts = st.one_of(st.integers(1, 100), st.integers(1, MAX_AMOUNT_MINOR - 100))


class LedgerMachine(RuleBasedStateMachine):
    engine: ClassVar[Engine]
    operations: ClassVar[Counter[str]] = Counter()

    def __init__(self) -> None:
        super().__init__()
        self.accounts: dict[UUID, ModelAccount] = {}
        self.entries: dict[UUID, ModelEntry] = {}
        self.accepted: list[Accepted] = []

    # --- helpers ----------------------------------------------------------------------

    def add_account(self, account_type: AccountType, currency: str, allow_negative: bool) -> None:
        account_id = service.open_account(
            self.engine,
            code=f"P-{uuid4()}",
            name="Property test",
            account_type=account_type,
            currency=currency,
            allow_negative=allow_negative,
        )
        self.accounts[account_id] = ModelAccount(account_type, currency, allow_negative)

    def change(self, line: LineSpec) -> int:
        """How a line moves its account's balance, on the account's normal side."""
        debit_normal = self.accounts[line.account_id].type in DEBIT_NORMAL
        sign = 1 if debit_normal == (line.direction == Direction.DEBIT) else -1
        return sign * line.money.amount_minor

    def totals_after(self, lines: tuple[LineSpec, ...]) -> dict[UUID, int]:
        totals: dict[UUID, int] = {}
        for line in lines:
            before = totals.get(line.account_id, self.accounts[line.account_id].balance)
            totals[line.account_id] = before + self.change(line)
        return totals

    def would_overdraw(self, lines: tuple[LineSpec, ...]) -> bool:
        return any(
            total < 0 and not self.accounts[account].allow_negative
            for account, total in self.totals_after(lines).items()
        )

    def record(self, entry_id: UUID, lines: tuple[LineSpec, ...], is_reversal: bool) -> None:
        for account, total in self.totals_after(lines).items():
            self.accounts[account].balance = total
        self.entries[entry_id] = ModelEntry(lines, is_reversal)

    def draw_lines(self, data: st.DataObject) -> tuple[LineSpec, ...]:
        """One to three balanced legs; a leg may debit and credit the same account."""
        currencies = sorted({a.currency for a in self.accounts.values()})
        lines: list[LineSpec] = []
        for _ in range(data.draw(st.integers(1, 3), label="legs")):
            currency = data.draw(st.sampled_from(currencies), label="currency")
            candidates = [i for i, a in self.accounts.items() if a.currency == currency]
            money = Money(data.draw(amounts, label="amount"), currency)
            lines.append(service.debit(data.draw(st.sampled_from(candidates)), money))
            lines.append(service.credit(data.draw(st.sampled_from(candidates)), money))
        return tuple(lines)

    def poster(self, key: str, lines: tuple[LineSpec, ...], text_: str) -> Callable[[], PostResult]:
        return lambda: service.post_entry(
            self.engine,
            client_id="property",
            idempotency_key=key,
            actor="property",
            description=text_,
            lines=lines,
        )

    def expect(self, action: Callable[[], PostResult], error: type[errors.LedgerError]) -> None:
        try:
            action()
        except error:
            return
        raise AssertionError(f"expected {error.__name__}")

    # --- operations -------------------------------------------------------------------

    @initialize()
    def start(self) -> None:
        # One unprotected account per currency lets protected ones be funded.
        for currency in CURRENCIES:
            self.add_account(AccountType.ASSET, currency, allow_negative=True)
        self.add_account(AccountType.LIABILITY, "INR", allow_negative=False)

    @precondition(lambda self: len(self.accounts) < MAX_ACCOUNTS)
    @rule(
        account_type=st.sampled_from(AccountType),
        currency=st.sampled_from(CURRENCIES),
        allow_negative=st.booleans(),
    )
    def open_account(self, account_type: AccountType, currency: str, allow_negative: bool) -> None:
        self.operations["open"] += 1
        self.add_account(account_type, currency, allow_negative)

    @rule(data=st.data())
    def post(self, data: st.DataObject) -> None:
        lines = self.draw_lines(data)
        key = str(uuid4())
        send = self.poster(key, lines, "post")
        if self.would_overdraw(lines):
            self.operations["post refused: funds"] += 1
            self.expect(send, errors.InsufficientFundsError)
            return
        self.operations["post"] += 1
        result = send()
        assert not result.replayed
        self.record(result.entry_id, lines, is_reversal=False)
        self.accepted.append(Accepted(key, result.entry_id, send, lines))

    @rule(data=st.data(), excess=st.integers(1, 100))
    def post_unbalanced(self, data: st.DataObject, excess: int) -> None:
        self.operations["post refused: unbalanced"] += 1
        first, *rest = self.draw_lines(data)
        bigger = Money(first.money.amount_minor + excess, first.money.currency)
        lines = (LineSpec(first.account_id, first.direction, bigger), *rest)
        self.expect(self.poster(str(uuid4()), lines, "bad"), errors.UnbalancedEntryError)

    @precondition(lambda self: self.entries)
    @rule(data=st.data())
    def reverse(self, data: st.DataObject) -> None:
        target = data.draw(st.sampled_from(list(self.entries)), label="entry to reverse")
        entry = self.entries[target]
        mirror = tuple(LineSpec(x.account_id, OPPOSITE[x.direction], x.money) for x in entry.lines)
        key = str(uuid4())

        def send() -> PostResult:
            return service.reverse_entry(
                self.engine,
                client_id="property",
                idempotency_key=key,
                actor="property",
                entry_id=target,
                description="reverse",
            )

        # In the order the database decides: the unique key fails on insert; at commit
        # the balance check runs before the reversal rules.
        if entry.reversed:
            self.operations["reverse refused: twice"] += 1
            self.expect(send, errors.AlreadyReversedError)
        elif self.would_overdraw(mirror):
            self.operations["reverse refused: funds"] += 1
            self.expect(send, errors.InsufficientFundsError)
        elif entry.is_reversal:
            self.operations["reverse refused: of a reversal"] += 1
            self.expect(send, errors.InvalidReversalError)
        else:
            self.operations["reverse"] += 1
            result = send()
            entry.reversed = True
            self.record(result.entry_id, mirror, is_reversal=True)
            self.accepted.append(Accepted(key, result.entry_id, send, mirror))

    @precondition(lambda self: self.accepted)
    @rule(data=st.data())
    def retry(self, data: st.DataObject) -> None:
        self.operations["retry"] += 1
        accepted = data.draw(st.sampled_from(self.accepted), label="request to retry")
        assert accepted.retry() == PostResult(accepted.entry_id, replayed=True)

    @precondition(lambda self: self.accepted)
    @rule(data=st.data())
    def reuse_key(self, data: st.DataObject) -> None:
        self.operations["key reuse refused"] += 1
        accepted = data.draw(st.sampled_from(self.accepted), label="key to reuse")
        different = self.poster(accepted.key, accepted.lines, "a different request")
        self.expect(different, errors.IdempotencyConflictError)

    # --- what must always hold --------------------------------------------------------

    @invariant()
    def balances_and_totals_agree(self) -> None:
        if not self.accounts:
            return
        ids = {"ids": list(self.accounts)}
        with self.engine.connect() as conn:
            view = conn.execute(
                text(
                    "SELECT account_id, balance_minor FROM v_account_balance "
                    "WHERE account_id = ANY(:ids)"
                ),
                ids,
            ).all()
            raw = conn.execute(
                text(
                    "SELECT account_id, currency, direction, sum(amount_minor) AS total "
                    "FROM journal_line WHERE account_id = ANY(:ids) "
                    "GROUP BY account_id, currency, direction"
                ),
                ids,
            ).all()
        model = {i: a.balance for i, a in self.accounts.items()}
        assert {row.account_id: row.balance_minor for row in view} == model

        summed = dict.fromkeys(self.accounts, 0)
        net_by_currency: Counter[str] = Counter()
        for row in raw:
            debit_normal = self.accounts[row.account_id].type in DEBIT_NORMAL
            summed[row.account_id] += int(row.total) * (
                1 if debit_normal == (row.direction == "DEBIT") else -1
            )
            net_by_currency[row.currency] += int(row.total) * (
                1 if row.direction == "DEBIT" else -1
            )
        assert summed == model
        assert all(net == 0 for net in net_by_currency.values())
        assert all(a.balance >= 0 or a.allow_negative for a in self.accounts.values())

    def teardown(self) -> None:
        """History is exactly the accepted entries, line for line: nothing changed,
        and no refused or retried request left anything behind."""
        if not self.accounts:
            return
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT entry_id, account_id, direction, amount_minor, currency "
                    "FROM journal_line WHERE account_id = ANY(:ids)"
                ),
                {"ids": list(self.accounts)},
            ).all()
        stored = Counter(
            (r.entry_id, r.account_id, str(r.direction), r.amount_minor, r.currency) for r in rows
        )
        expected = Counter(
            (i, x.account_id, str(x.direction), x.money.amount_minor, x.money.currency)
            for i, e in self.entries.items()
            for x in e.lines
        )
        assert stored == expected


def test_ledger_matches_its_model(app_engine: Engine) -> None:
    examples, steps = BUDGETS[os.environ.get("VERILEDGER_PROPERTY_PROFILE", "dev")]
    LedgerMachine.engine = app_engine
    LedgerMachine.operations.clear()
    run_state_machine_as_test(
        LedgerMachine,
        settings=settings(
            max_examples=examples,
            stateful_step_count=steps,
            deadline=None,  # real commits: single steps can exceed the 200 ms default
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )
    ran = LedgerMachine.operations
    sys.stdout.write(f"\nledger operations: {sum(ran.values())} {dict(sorted(ran.items()))}\n")
    # A run that never reaches a rule proves nothing about it.
    assert {name for name, count in ran.items() if count} >= {
        "post",
        "post refused: funds",
        "post refused: unbalanced",
        "reverse",
        "retry",
        "key reuse refused",
    }
