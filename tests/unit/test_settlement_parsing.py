"""Reading a bank's settlement file. The file is untrusted: anything malformed refuses
the whole file, and an error names where, never what was there."""

import hashlib

import pytest

from veriledger.ledger.money import MAX_AMOUNT_MINOR
from veriledger.reconciliation.models import MAX_LINES, SettlementDirection
from veriledger.reconciliation.parsing import (
    HEADER,
    MAX_FILE_BYTES,
    SettlementFileError,
    parse,
)

PAYMENT = "0f8fad5b-d9cb-469f-a165-70867728950e"


def csv(*rows: str, header: str = ",".join(HEADER)) -> bytes:
    return ("\n".join([header, *rows]) + "\n").encode()


def refused(data: bytes, where: str) -> str:
    with pytest.raises(SettlementFileError) as caught:
        parse(data, currency="INR")
    message = str(caught.value)
    assert message.startswith(where), message
    return message


def test_a_good_file_gives_its_lines_in_minor_units() -> None:
    data = csv(f"UTR001,{PAYMENT},CR,1250.50,INR", "UTR002,,DR,7,INR")
    parsed = parse(data, currency="INR")
    first, second = parsed.lines
    assert (first.line_number, first.bank_ref, first.our_reference) == (1, "UTR001", PAYMENT)
    assert (first.direction, first.amount_minor) == (SettlementDirection.IN, 125_050)
    assert (second.our_reference, second.direction, second.amount_minor) == (
        None,
        SettlementDirection.OUT,
        700,
    )
    assert parsed.net_minor == 125_050 - 700
    assert parsed.sha256 == hashlib.sha256(data).hexdigest()


def test_a_file_with_only_its_header_has_no_lines() -> None:
    parsed = parse(csv(), currency="INR")
    assert (parsed.lines, parsed.net_minor) == ((), 0)


def test_windows_line_endings_a_byte_order_mark_and_padding_are_accepted() -> None:
    data = "﻿" + ",".join(HEADER) + "\r\n" + f" UTR001 , {PAYMENT.upper()} ,CR, 0.05 ,INR\r\n"
    (line,) = parse(data.encode(), currency="INR").lines
    assert (line.bank_ref, line.our_reference, line.amount_minor) == ("UTR001", PAYMENT, 5)


def test_a_quoted_field_may_hold_a_comma() -> None:
    (line,) = parse(csv('"UTR,001",,CR,1,INR'), currency="INR").lines
    assert line.bank_ref == "UTR,001"


@pytest.mark.parametrize(
    ("amount", "minor"),
    [("1", 100), ("1.5", 150), ("1.05", 105), ("0.01", 1), ("10000000000", MAX_AMOUNT_MINOR)],
)
def test_amounts_convert_exactly(amount: str, minor: int) -> None:
    (line,) = parse(csv(f"UTR001,,CR,{amount},INR"), currency="INR").lines
    assert line.amount_minor == minor


@pytest.mark.parametrize(
    "amount",
    [
        "0",
        "0.00",
        "-1",
        "+1",
        "1.234",
        "1,000",
        "1e3",
        "NaN",
        "Infinity",
        "",
        ".5",
        "5.",
        "10000000000.01",
        "1" * 40,
        "\u0661",  # an Arabic-Indic digit one, which int() and Decimal accept
    ],
)
def test_an_amount_that_is_not_a_plain_positive_two_place_number_is_refused(amount: str) -> None:
    message = refused(csv(f'UTR001,,CR,"{amount}",INR'), "line 2, amount:")
    assert amount not in message or amount == ""


@pytest.mark.parametrize(
    ("row", "where"),
    [
        ("UTR001,,XX,1,INR", "line 2, type:"),
        ("UTR001,,cr,1,INR", "line 2, type:"),
        ("UTR001,,CR,1,USD", "line 2, currency:"),
        (",,CR,1,INR", "line 2, bank_ref:"),
        ("   ,,CR,1,INR", "line 2, bank_ref:"),
        ("UTR\x00001,,CR,1,INR", "line 2, bank_ref:"),
        ("UTR001,ref‮,CR,1,INR", "line 2, our_reference:"),
        ("UTR001,,CR,1", "line 2:"),
        ("UTR001,,CR,1,INR,extra", "line 2:"),
    ],
)
def test_a_malformed_line_is_refused_with_where_it_is(row: str, where: str) -> None:
    refused(csv(row), where)


def test_a_field_longer_than_255_characters_is_refused() -> None:
    refused(csv(f"{'U' * 256},,CR,1,INR"), "line 2, bank_ref:")


def test_a_line_reference_repeated_in_the_file_is_refused() -> None:
    refused(csv("UTR001,,CR,1,INR", "UTR002,,CR,1,INR", "UTR001,,DR,1,INR"), "line 4, bank_ref:")


def test_an_empty_line_in_the_middle_is_refused() -> None:
    refused(csv("UTR001,,CR,1,INR", "", "UTR002,,CR,1,INR"), "line 3:")


@pytest.mark.parametrize(
    "header",
    ["", "bank_ref,our_reference,type,amount", "BANK_REF,our_reference,type,amount,currency"],
)
def test_the_header_must_be_exactly_the_expected_one(header: str) -> None:
    refused(csv("UTR001,,CR,1,INR", header=header), "line 1:")


def test_an_empty_file_is_refused() -> None:
    refused(b"", "line 1:")


def test_a_file_that_is_not_utf8_is_refused_without_quoting_it() -> None:
    message = refused(csv("UTR001,,CR,1,INR") + b"UTR\xff002,,CR,1,INR\n", "file:")
    assert "\\xff" not in message


def test_a_broken_quote_is_refused() -> None:
    refused(csv('"UTR001,,CR,1,INR'), "line")


def test_a_file_larger_than_the_limit_is_refused_before_it_is_read() -> None:
    refused(b"x" * (MAX_FILE_BYTES + 1), "file:")


def test_more_lines_than_a_batch_may_hold_are_refused() -> None:
    rows = [f"U{n},,CR,1,INR" for n in range(MAX_LINES + 1)]
    refused(csv(*rows), f"line {MAX_LINES + 2}:")


def test_the_reference_is_kept_as_sent_when_it_is_not_a_payment_id() -> None:
    (line,) = parse(csv("UTR001,INV-42/A,CR,1,INR"), currency="INR").lines
    assert line.our_reference == "INV-42/A"
