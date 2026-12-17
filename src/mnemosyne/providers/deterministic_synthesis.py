"""Standalone deterministic synthesis over authorized extracted spans."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from fractions import Fraction
from functools import reduce
from operator import add, mul, sub

ARITHMETIC_OPERATIONS = frozenset({"add", "subtract", "multiply", "divide"})
_OPERATIONS = ARITHMETIC_OPERATIONS | {"compose_date", "count", "date_diff"}
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# A plain decimal, or the strict comma-grouped form 1,234,567(.89); either may carry one
# leading currency symbol after the sign. '1,00', '1,0000', '1, 000' and '1.000,5' stay ambiguous.
_DECIMAL = re.compile(r"(-?)([$€£¥]?)((?:0|[1-9][0-9]*)|[1-9][0-9]{0,2}(?:,[0-9]{3})+)(?:\.([0-9]+))?")
_YEAR = re.compile(r"[0-9]{4}")
_MONTH = re.compile(r"[0-9]{2}")
_DAY = re.compile(r"[0-9]{2}")
_MONTHS = {
    name: number
    for number, name in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        1,
    )
}
_MAX_SPANS = 16
_MAX_CID_LENGTH = 256
_MAX_QUOTE_LENGTH = 128
_MAX_DIGITS = 64
_MAX_SCALE = 18


class DeterministicSynthesisError(ValueError):
    """Raised when deterministic synthesis cannot safely resolve a request."""


def _fail() -> DeterministicSynthesisError:
    return DeterministicSynthesisError("deterministic synthesis request is invalid")


def _validate_spans(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_SPANS:
        raise _fail()
    spans: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"cid", "quote"}:
            raise _fail()
        cid, quote = item["cid"], item["quote"]
        if (
            not isinstance(cid, str)
            or not isinstance(quote, str)
            or not cid
            or not quote
            or len(cid) > _MAX_CID_LENGTH
            or len(quote) > _MAX_QUOTE_LENGTH
        ):
            raise _fail()
        identity = (cid, quote)
        if identity in seen:
            raise _fail()
        seen.add(identity)
        spans.append({"cid": cid, "quote": quote})
    return spans


def _parse_decimal(value: str) -> tuple[Fraction, str]:
    """The quoted value and its currency symbol ('' when it has none)."""
    match = _DECIMAL.fullmatch(value)
    if match is None:
        raise _fail()
    sign, symbol, integer, fraction = match.groups()
    digits = integer.replace(",", "") + (fraction or "")
    scale = len(fraction or "")
    if len(digits) > _MAX_DIGITS or scale > _MAX_SCALE:
        raise _fail()
    return Fraction(int(digits) * (-1 if sign else 1), 10**scale), symbol


def _canonical_decimal(value: Fraction) -> str:
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    scale = max(twos, fives)
    if denominator != 1 or scale > _MAX_SCALE:
        raise _fail()

    scaled = abs(value.numerator) * 10**scale // value.denominator
    digits = str(scaled)
    integer_digits = max(1, len(digits) - scale)
    if integer_digits + scale > _MAX_DIGITS:
        raise _fail()
    if scale:
        digits = digits.zfill(scale + 1)
        text = f"{digits[:-scale]}.{digits[-scale:]}".rstrip("0").rstrip(".")
    else:
        text = digits
    if value < 0 and scaled:
        text = f"-{text}"
    return text


def _arithmetic(operation: str, spans: list[dict[str, str]]) -> str:
    parsed = [_parse_decimal(span["quote"]) for span in spans]
    if len({symbol for _, symbol in parsed if symbol}) > 1:
        raise _fail()  # dollars plus euros has no deterministic answer
    values = [value for value, _ in parsed]
    if operation == "add":
        result = reduce(add, values)
    elif operation == "subtract":
        result = reduce(sub, values)
    elif operation == "multiply":
        result = reduce(mul, values)
    else:
        if any(value == 0 for value in values[1:]):
            raise _fail()
        result = reduce(lambda left, right: left / right, values)
    return _canonical_decimal(result)


def _compose_date(spans: list[dict[str, str]]) -> str:
    if len(spans) != 3:
        raise _fail()
    year_text, month_text, day_text = (span["quote"] for span in spans)
    if _YEAR.fullmatch(year_text) is None or _DAY.fullmatch(day_text) is None:
        raise _fail()
    if _MONTH.fullmatch(month_text):
        month = int(month_text)
    else:
        month = _MONTHS.get(month_text.lower(), 0)
    try:
        return date(int(year_text), month, int(day_text)).isoformat()
    except ValueError:
        raise _fail() from None


def _date_diff(spans: list[dict[str, str]]) -> str:
    if len(spans) != 2 or any(_ISO_DAY.fullmatch(span["quote"]) is None for span in spans):
        raise _fail()
    try:
        first, second = (date.fromisoformat(span["quote"]) for span in spans)
    except ValueError:
        raise _fail() from None
    return str(abs((second - first).days))


class DeterministicSynthesizer:
    """Resolve allowlisted operations without models, I/O, or code execution."""

    def synthesize(self, payload: Mapping[str, object]) -> dict[str, object]:
        if not isinstance(payload, Mapping) or set(payload) != {"operation", "spans"}:
            raise _fail()
        operation = payload["operation"]
        if not isinstance(operation, str) or operation not in _OPERATIONS:
            raise _fail()
        spans = _validate_spans(payload["spans"])
        if operation in ARITHMETIC_OPERATIONS:
            answer = _arithmetic(operation, spans)
        elif operation == "count":
            # Spans are already distinct (cid, quote) pairs: one per counted instance.
            answer = str(len(spans))
        elif operation == "date_diff":
            answer = _date_diff(spans)
        else:
            answer = _compose_date(spans)
        return {
            "answer": answer,
            "operation": operation,
            "provenance": spans,
            "unresolved": False,
        }
