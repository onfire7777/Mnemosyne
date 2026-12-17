"""Privacy policy primitives: PII tags, residency, and erasure modes."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any

from mnemosyne.text import NATIVE


class ErasureMode(str, Enum):
    TOMBSTONE_RECOMPUTE = "tombstone_recompute"
    HARD_DELETE_LEGAL = "hard_delete_legal"


EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Bare digit runs (epoch timestamps, ids) are not phones: need separators, (area code) or +1.
PHONE_RE = re.compile(
    r"(?:\+1[-. ]?\(?\d{3}\)?[-. ]?\d{3}[-. ]?\d{4}|(?:\b1[-. ])?(?:\(\d{3}\)\s?|\b\d{3}[-. ])\d{3}[-. ]\d{4})\b"
)
SSN_RE = re.compile(r"\b(?!000|666|9\d{2})\d{3}[- ](?!00)\d{2}[- ](?!0000)\d{4}\b")
PAYMENT_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_DOB_DATE = (
    r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|"
    r"\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?,?\s+\d{4})"
)
# Labels ("DOB: ...") and ordinary phrasing ("my date of birth is ...",
# "was born on ...") both identify a birth date.
DOB_RE = re.compile(
    r"\b(?:(?:dob|d\.o\.b\.?|date of birth|birth\s*date|birthday)\s*(?:[:#-]|\b(?:is|was|=)\b)?\s*"
    r"|(?:was\s+)?born\s+(?:on\s+)?)"
    + _DOB_DATE + r"\b",
    re.I,
)
PASSPORT_RE = re.compile(r"\bpassport(?:\s+(?:no\.?|number|id))?\s*[:#-]?\s*[A-Z0-9]{6,9}\b", re.I)
# A capitalised street name and suffix, so prose like "3 workers the same way" is not an address.
STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+(?:[A-Za-z0-9.'-]+\s+){0,5}(?:[A-Z][A-Za-z.'-]*|\d+(?:st|nd|rd|th))\s+"
    r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Lane|Ln\.?|"
    r"Drive|Dr\.?|Court|Ct\.?|Circle|Cir\.?|Way|Parkway|Pkwy\.?)\b"
)
RESIDENCY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclass(slots=True)
class PrivacyClassification:
    pii_tags: list[str]
    residency: str
    erasure_mode: ErasureMode

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["erasure_mode"] = self.erasure_mode.value
        return data


def classify_privacy(text: str, residency: str = "local", legal_erasure: bool = False) -> PrivacyClassification:
    return PrivacyClassification(
        pii_tags=detect_pii_tags(text),
        residency=residency,
        erasure_mode=ErasureMode.HARD_DELETE_LEGAL if legal_erasure else ErasureMode.TOMBSTONE_RECOMPUTE,
    )


# Necessary substrings only. Full matches, boundaries and checksums still run
# on the original text. Even a phone with a parenthesized area code ends in
# seven digits, and cards can have repeated separators.
_LONG_NUMBER = re.compile(r"\d(?:[. -]*\d){6}")
_IP_OCTET = re.compile(r"\d\.\d{1,3}\.\d")
_STREET_NUMBER = re.compile(r"\d\s")
_NUMERIC_HINTS = getattr(NATIVE, "numeric_privacy_hints", None)
_DIGIT = re.compile(r"\d")
type _Rule = tuple[str, re.Pattern[str], Callable[[str], bool] | None]


def _pii_rules(text: str, *, redact: bool = False) -> Iterator[_Rule]:
    if "@" in text:
        yield "email", EMAIL_RE, None
    if _NUMERIC_HINTS and text.isascii():
        long_number, ip, street = _NUMERIC_HINTS(text)
    elif _DIGIT.search(text):
        long_number = _LONG_NUMBER.search(text)
        ip = "." in text and _IP_OCTET.search(text)
        street = _STREET_NUMBER.search(text)
    else:
        long_number = ip = street = False
    if long_number:
        yield "ssn", SSN_RE, None
        phone = ("phone", PHONE_RE, None)
        card = ("payment-card", PAYMENT_CARD_CANDIDATE_RE, _valid_payment_card)
        # Labels are phone-first. Mask a valid card before any overlapping phone.
        yield from ((card, phone) if redact else (phone, card))
    if ip:
        yield "ip-address", IPV4_RE, _valid_ipv4
    # Avoid a second large copy of an entire document. re.I also recognizes
    # dotted and dotless I in "birth" and a long s in "passport".
    folded = text.casefold() if len(text) <= 65536 else None
    if folded is None or any(word in folded for word in ("dob", "d.o.b", "born", "birth", "ı", "i\u0307")):
        yield "date-of-birth", DOB_RE, None
    if folded is None or "passport" in folded:
        yield "passport", PASSPORT_RE, None
    if street:
        yield "street-address", STREET_ADDRESS_RE, None


def detect_pii_tags(text: str) -> list[str]:
    return [
        tag for tag, pattern, valid in _pii_rules(text)
        if (pattern.search(text) if valid is None else any(valid(m[0]) for m in pattern.finditer(text)))
    ]


def redact_pii_text(text: str) -> str:
    for tag, pattern, valid in _pii_rules(text, redact=True):
        marker = f"[REDACTED:{tag}]"
        if valid is None:
            text = pattern.sub(marker, text)
        else:
            text = pattern.sub(lambda m: marker if valid(m[0]) else m[0], text)
    return text


def _valid_payment_card(text: str) -> bool:
    digits = _digits(text)
    if not 13 <= len(digits) <= 19:
        return False
    if len(set(digits)) < 2:
        return False
    checksum = 0
    parity = len(digits) % 2
    for index, char in enumerate(digits):
        value = int(char)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        checksum += value
    return checksum % 10 == 0


def _valid_ipv4(value: str) -> bool:
    try:
        return all(0 <= int(part) <= 255 for part in value.split("."))
    except ValueError:
        return False


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def normalize_residency(value: str | None) -> str:
    if value is None:
        residency = "local"
    elif isinstance(value, str):
        residency = value.strip().lower()
    else:
        raise ValueError(f"invalid residency label: {value!r}")
    if not RESIDENCY_RE.fullmatch(residency):
        raise ValueError(f"invalid residency label: {value!r}")
    return residency


def enforce_residency(residency: str, allowed: tuple[str, ...]) -> None:
    normalized_allowed = tuple(normalize_residency(item) for item in allowed)
    if normalized_allowed and residency not in normalized_allowed:
        allowed_text = ", ".join(normalized_allowed)
        raise ValueError(f"residency {residency!r} is not allowed by this runtime; allowed: {allowed_text}")


def normalize_residency_transfer(value: str) -> tuple[str, str]:
    if "->" in value:
        source, target = value.split("->", 1)
    elif ":" in value:
        source, target = value.split(":", 1)
    else:
        raise ValueError(f"invalid residency transfer rule: {value!r}")
    return normalize_residency(source), normalize_residency(target)


def normalize_residency_transfers(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        f"{source}->{target}"
        for source, target in (normalize_residency_transfer(item) for item in values if item)
    )


def enforce_residency_transfer(
    source_residency: str,
    target_residency: str | None,
    allowed_transfers: tuple[str, ...],
) -> bool:
    if target_residency is None:
        return False
    source = normalize_residency(source_residency)
    target = normalize_residency(target_residency)
    if source == target:
        return False
    normalized_transfers = {normalize_residency_transfer(item) for item in allowed_transfers if item}
    if (source, target) not in normalized_transfers:
        allowed_text = ", ".join(f"{left}->{right}" for left, right in sorted(normalized_transfers)) or "none"
        raise ValueError(
            f"cross-region residency transfer {source!r}->{target!r} is not allowed by this runtime; "
            f"allowed transfers: {allowed_text}"
        )
    return True
