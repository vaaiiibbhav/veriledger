"""The demo traffic generator's choices, which need no database."""

import random
from uuid import uuid4

import pytest
from sqlalchemy import make_url

from veriledger.api.routes import Submission
from veriledger.db import make_engine
from veriledger.demo import traffic

ACCOUNTS = traffic.Accounts(uuid4(), {w: uuid4() for w in traffic.WALLETS})
WAITING = [
    traffic.Waiting(uuid4(), kind, amount)
    for kind, amount in [("PAYMENT", 500_000), ("PAYOUT", 12_000), ("PAYOUT", 3_000)] * 4
]
FUNDED = dict.fromkeys(traffic.WALLETS, 1_000_000)


def rounds(balances: dict[str, int], count: int = 500) -> list[list[dict[str, object]]]:
    chance = random.Random(2026)  # noqa: S311  (synthetic traffic, not security)
    return [traffic.next_payments(chance, ACCOUNTS, balances) for _ in range(count)]


def test_every_payment_is_one_the_api_accepts() -> None:
    for batch in rounds(FUNDED):
        for body in batch:
            Submission.model_validate(body)


def test_a_round_brings_deposits_payouts_repeats_and_overdrafts() -> None:
    kinds = set()
    for batch in rounds(FUNDED):
        first = batch[0]
        if first["kind"] == "PAYMENT":
            kinds.add("deposit")
        elif len(batch) == 2:
            kinds.add("repeat")
            assert {k: v for k, v in batch[1].items() if k != "external_ref"} == {
                k: v for k, v in first.items() if k != "external_ref"
            }
            assert batch[1]["external_ref"] != first["external_ref"]
        elif first["amount_minor"] == 1_000_001:
            kinds.add("overdraft")
        else:
            kinds.add("payout")
    assert kinds == {"deposit", "payout", "repeat", "overdraft"}


@pytest.mark.parametrize("wallet", traffic.WALLETS)
def test_a_wallet_running_low_is_topped_up_first(wallet: str) -> None:
    balances = FUNDED | {wallet: 0}
    for batch in rounds(balances):
        for body in batch:
            if body["debit_account_id"] == str(ACCOUNTS.wallets[wallet]):
                pytest.fail("a payout from an empty wallet would only ever be rejected")


def test_payouts_go_to_a_named_vendor_and_deposits_come_from_the_bank() -> None:
    for batch in rounds(FUNDED):
        for body in batch:
            if body["kind"] == "PAYOUT":
                assert body["counterparty_ref"] in traffic.VENDORS
                assert body["credit_account_id"] == str(ACCOUNTS.bank)
            else:
                assert body["debit_account_id"] == str(ACCOUNTS.bank)


def test_a_round_that_cannot_reach_the_database_is_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    unreachable = make_engine(make_url("postgresql+psycopg://nobody:x@127.0.0.1:1/none"))
    traffic.one_round(unreachable, random.Random(1), ACCOUNTS, "http://127.0.0.1:1", "key")  # noqa: S311
    assert "skipping this round" in caplog.text


def files(count: int = 300) -> list[list[traffic.BankLine]]:
    chance = random.Random(7)  # noqa: S311  (synthetic traffic, not security)
    return [traffic.settlement_lines(chance, WAITING) for _ in range(count)]


def test_a_bank_file_names_each_waiting_payment_at_most_once_and_nothing_else() -> None:
    known = {str(w.id): w for w in WAITING}
    for lines in files():
        named = [line.reference for line in lines if line.reference]
        assert len(named) == len(set(named))
        assert set(named) <= set(known)
        assert len({line.bank_ref for line in lines}) == len(lines)


def test_bank_files_bring_exact_fee_mismatched_unknown_and_left_out_lines() -> None:
    seen = set()
    for lines in files():
        by_reference = {line.reference: line for line in lines}
        for waiting in WAITING:
            line = by_reference.get(str(waiting.id))
            if line is None:
                seen.add("left out")
                continue
            assert line.direction == ("IN" if waiting.kind == "PAYMENT" else "OUT")
            difference = line.amount_minor - waiting.amount_minor
            if difference == 0:
                seen.add("exact")
            elif waiting.kind == "PAYMENT":
                assert -traffic.FEE_TOLERANCE_MINOR <= difference < 0  # a fee the bank kept
                seen.add("fee")
            else:
                assert difference > traffic.FEE_TOLERANCE_MINOR  # more than any fee
                seen.add("mismatch")
        if any(not line.reference for line in lines):
            seen.add("unknown")
    assert seen == {"exact", "fee", "mismatch", "unknown", "left out"}


def test_an_unknown_line_can_never_pass_for_a_demo_payment() -> None:
    """Every demo payment is whole rupees, so an unknown line with paise cannot be paired
    with a payment by amount, and stays unknown."""
    unknown = [line for lines in files() for line in lines if not line.reference]
    assert unknown
    assert all(line.amount_minor % 100 for line in unknown)
