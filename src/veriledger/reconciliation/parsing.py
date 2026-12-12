"""Reading a bank's settlement file (ADR-0008).

The file is untrusted. Any error refuses the whole file, so a batch is never imported in
part, and the message says where the error is but never repeats what the file held.
"""

import csv
import hashlib
import io
import re
import unicodedata
import uuid
from dataclasses import dataclass

from veriledger.ledger.money import MAX_AMOUNT_MINOR
from veriledger.reconciliation.models import MAX_LINES, SettlementDirection

HEADER = ("bank_ref", "our_reference", "type", "amount", "currency")
MAX_FILE_BYTES = 32 * 1024 * 1024  # far above MAX_LINES lines of the longest fields used
MAX_FIELD_CHARS = 255  # the tables' own limit on references
_AMOUNT = re.compile(r"[0-9]+(?:\.[0-9]{1,2})?")  # [0-9], not \d: \d also matches other digits
_DIRECTIONS = {"CR": SettlementDirection.IN, "DR": SettlementDirection.OUT}


class SettlementFileError(ValueError):
    """The file is refused. The message names a line and a column, never their content."""


@dataclass(frozen=True)
class SettlementLineData:
    line_number: int  # 1 for the first line after the header
    bank_ref: str
    our_reference: str | None
    direction: SettlementDirection
    amount_minor: int


@dataclass(frozen=True)
class SettlementFile:
    lines: tuple[SettlementLineData, ...]
    net_minor: int  # money in minus money out, as the batch row states it
    sha256: str


def parse(data: bytes, *, currency: str) -> SettlementFile:
    if len(data) > MAX_FILE_BYTES:
        raise SettlementFileError(f"file: larger than {MAX_FILE_BYTES} bytes")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SettlementFileError("file: not UTF-8 text") from None

    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    lines: list[SettlementLineData] = []
    seen: set[str] = set()
    try:
        header = next(reader, None)
        if header is None or tuple(field.strip() for field in header) != HEADER:
            raise SettlementFileError(f"line 1: the header must be {','.join(HEADER)}")
        for row in reader:
            where = f"line {reader.line_num}"
            if len(lines) == MAX_LINES:
                raise SettlementFileError(f"{where}: a file holds at most {MAX_LINES} lines")
            line = _line(row, where, len(lines) + 1, currency)
            if line.bank_ref in seen:
                raise SettlementFileError(f"{where}, bank_ref: repeated in this file")
            seen.add(line.bank_ref)
            lines.append(line)
    except csv.Error:
        raise SettlementFileError(f"line {reader.line_num}: not valid CSV") from None

    net = sum(
        x.amount_minor if x.direction is SettlementDirection.IN else -x.amount_minor for x in lines
    )
    return SettlementFile(tuple(lines), net, hashlib.sha256(data).hexdigest())


def _line(row: list[str], where: str, number: int, currency: str) -> SettlementLineData:
    if len(row) != len(HEADER):
        raise SettlementFileError(f"{where}: expected {len(HEADER)} fields")
    fields = dict(zip(HEADER, (field.strip() for field in row), strict=True))
    for name, value in fields.items():
        if len(value) > MAX_FIELD_CHARS or any(unicodedata.category(c)[0] == "C" for c in value):
            # Category C: control, format (bidi overrides), surrogate and unassigned.
            raise SettlementFileError(
                f"{where}, {name}: at most {MAX_FIELD_CHARS} printable characters"
            )
    if not fields["bank_ref"]:
        raise SettlementFileError(f"{where}, bank_ref: required")
    direction = _DIRECTIONS.get(fields["type"])
    if direction is None:
        raise SettlementFileError(f"{where}, type: must be CR or DR")
    amount_minor = _minor_units(fields["amount"])
    if amount_minor is None:
        raise SettlementFileError(
            f"{where}, amount: must be a positive amount with at most two decimal places, "
            "within the payment limit"
        )
    if fields["currency"] != currency:
        raise SettlementFileError(f"{where}, currency: must be the account's currency")
    return SettlementLineData(
        number, fields["bank_ref"], _reference(fields["our_reference"]), direction, amount_minor
    )


def _minor_units(amount: str) -> int | None:
    if not _AMOUNT.fullmatch(amount):
        return None
    whole, _, fraction = amount.partition(".")
    minor = int(whole) * 100 + int(fraction.ljust(2, "0") or "0")
    return minor if 0 < minor <= MAX_AMOUNT_MINOR else None


def _reference(value: str) -> str | None:
    """A payment id in any letter case is kept in its usual form, so it compares equal to
    the id as the database prints it. Anything else is kept as sent."""
    if not value:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return value
