"""Multi-session event ledger and set-aggregation synthesis engine.

Compiles distinct user actions, purchases, activities, and counts across
multiple conversational sessions. Provides canonical deduplication and dual
category set aggregation (strict core items vs. inclusive/accessory items)
to decisively answer multi-session aggregation questions.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date
from itertools import chain
from operator import itemgetter
from typing import Any

from mnemosyne._nouns import singular_noun
from mnemosyne.text import _TURN_LABEL, _turn_role
from mnemosyne._temporal_anchors import _DATE_FOLD, _SENTENCE_BREAK, _SMALL_CARDINALS

_SYMBOL = {"USD": "$", "EUR": "€", "GBP": "£"}
_CURRENCY = {name: code for code, sign in _SYMBOL.items() for name in (code.lower(), sign)}
_CURRENCY.update(dollar="USD", dollars="USD", buck="USD", bucks="USD", euro="EUR", euros="EUR",
                 pound="GBP", pounds="GBP")
_CODES = "|".join(_SYMBOL)
_CASH_WORDS = _CODES + r"|dollars?|bucks?|euros?"
_SUFFIX = _CASH_WORDS + r"|pounds?"
_WHOLE = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
_MARK = r"[$€£]|" + _CODES
# A price must end at a number boundary. Reject a broken thousands group or
# a truncated decimal instead of silently turning $12,34 into $12.
_PRICE = (r"(?:(?P<prefix>" + _MARK + r")\s*)?"
          r"(?P<amount>" + _WHOLE + r"(?:\.\d{1,2})?)(?!\d|[.,]\d)"
          r"(?:\s*(?P<suffix>" + _SUFFIX + r")\b)?(?!\w)")
_PRICE_HINT = re.compile(_MARK + r"|\d\s*(?:" + _SUFFIX + r")\b|spent|paid", re.I)
_QUOTATION = re.compile(r'''"[^"]*"|“[^”]*”|(?<!\w)'(?:[^']|'(?=\w))*'(?!\w)|‘[^’]*’''')
_TITLE = r"\b(?:mr|ms|dr)\."
_BREAK = re.compile(
    r"""(?=["'“‘;\s])(?:""" + _QUOTATION.pattern + r"|(?<!" + _TITLE + r")(?<!\bmrs\.)"
    + _SENTENCE_BREAK + r"|[;\n]+)", re.I,
)
_PAID = (r"paid|spent|did\s+(?:pay|spend)|remember\s+(?:paying|spending)"
         r"|had\s+to\s+(?:spend|pay)(?:\s+an\s+additional)?")
_PAYMENT = re.compile(
    r"(?:\b(?P<verb>" + _PAID + r")\s+|(?=[$€£]))"
    r"(?:(?P<estimate>around|about|approximately|roughly)\s+)?" + _PRICE
    + r"(?:\s+at\s+[\w'’& -]+?)?\s+(?:on|for)\s+(?P<item>(?:" + _TITLE + r"|\bmrs\.|[\w'’&% -])+?)"
    r"(?:\s+in\s+(?P<year>(?:19|20)\d{2}))?"
    r"(?=\s*(?:[.,;!\n()]|$)|\s+(?:and|but)\s+(?:[$€£]|\w+\s+(?:spent|paid)\b|(?:i|we|they|he|she|you|"
    + _PAID + r"|bought|picked|cost|purchased|ordered)\b))", re.I,
)
_PAYMENT_HINT = re.compile(r"\b(?:paid|spent|pay|spend)(?:ing)?\b|it was |(?:^|[:;]\s*)[$€£]", re.I | re.M)
_PAYER = re.compile(
    r"\b(?:i|we)(?:['’]ve)?\s+(?:(?:just|recently|actually|also|only|have|had|already|both|each|once)\s+)*$", re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:if|unless|suppose|imagine|assuming|hypothetically|whether|maybe|perhaps|might|could|would|"
    r"unsure|not sure|wish|claims?|claimed|ask(?:s|ed)?|said|says?|wrote|quoted?|told|according to|example|pretend)\b"
    r"|\b(?:thinks?|thought|guess)(?:\s+that)?\s+(?:I|we)(?:\s+\w+){0,3}\s*$"
    r"|[“”\"‘>]|(?<!\w)'", re.I,
)
_REQUEST = re.compile(r"\b(?:wonder(?:ing)? if you (?:could|can|would)|can (?:already )?imagine (?:how|wearing|using))\b", re.I)
_ITEM_COST = re.compile(
    r"\b(?:I|we)\s+(?:(?:also|recently|just)\s+)*(?:got|bought|purchased|ordered)\b[^;!?]*"
    r"\bit was (?:around |about )?(?:[$€£]\d+(?:\.\d{1,2})? plus )?$", re.I,
)
_LINK = re.compile(r"\s*(?:(?:,\s*)?(?:and|but|plus|then)\b|,)\s*", re.I)
_FOLLOW_ON = re.compile(
    r"\b(?:I|we)\s+(?:just\s+|also\s+)?(?:bought|got|went|sold|drove|wore|ate|ran|left|took|\w+ed)"
    r"\b(?:[^,;.!?]|[,.](?=\d))*(?:,\s*|\s+and\s+)(?:also\s+)?$", re.I,
)


def _uncertain(text):
    return _UNCERTAIN.search(text) and _UNCERTAIN.search(_REQUEST.sub("", text))


_MULTIPLE = re.compile(r"""[;\n"“‘]|[.!?]\s|(?<!\w)'""")


def _statements(text):
    """Bound each statement in the original source. Skip embedded quotations."""
    start = 0
    for match in _BREAK.finditer(text) if _MULTIPLE.search(text) else ():
        yield start, match.start()
        start = match.end()
    yield start, len(text)


def _payments(text, statements=None):
    """Accept a speaker's payments and linked list items, keeping the original offsets."""
    if not _PAYMENT_HINT.search(text):
        return
    for start, end in statements if statements is not None else _statements(text):
        linked = None
        for match in _PAYMENT.finditer(text, start, end):
            if linked is not None and _LINK.fullmatch(text, linked, match.start()):
                linked = match.end()
                yield match
                continue
            prefix = text[start:match.start()].lstrip(" \t\n;")
            if _uncertain(prefix) or text[end - 1] == "?":
                continue
            if (not prefix or prefix.strip().lower() in {"user:", "human:", "assistant:"}
                    or match["verb"] and (_PAYER.search(prefix) or _FOLLOW_ON.search(prefix))
                    or not match["verb"] and _ITEM_COST.search(prefix)):
                linked = match.end()
                yield match


def _price(match, *, implicit=False):
    prefix, suffix = match["prefix"], match["suffix"]
    if prefix:
        prefix = _CURRENCY[prefix.translate(_DATE_FOLD).lower()]
    if suffix:
        suffix = _CURRENCY[suffix.translate(_DATE_FOLD).lower()]
    if prefix and suffix and prefix != suffix:
        return None
    unit = prefix or suffix or ("USD" if implicit else None)
    if not unit:
        return None
    raw = match["amount"].replace(",", "")
    value = float(raw)
    if len(raw) > 15:
        if not math.isfinite(value):
            return None
        from decimal import Decimal
        if Decimal(raw) != Decimal(str(value)):
            return None
    return unit, value


_NUMBER_WORDS = {word: n for n, word in enumerate(_SMALL_CARDINALS[:13])}
_QUANTITY = "|".join(_SMALL_CARDINALS[1:13])
_COUNT_TOKEN = _WHOLE + "|" + _QUANTITY


def _count_value(raw: str) -> int | None:
    """Keep the same whole number in indexed facts and the numeric ledger."""
    if not raw[0].isdecimal():
        return _NUMBER_WORDS.get(raw.translate(_DATE_FOLD).lower())
    digits = raw.replace(",", "").lstrip("0") or "0"
    if len(digits) > 308:
        return None
    value = int(digits)
    return value if len(digits) <= 15 or float(value) == value else None


_INVENTORY = re.compile(
    r"\b(?:I|we)(?P<perfect>['’]ve)?\s+(?:(?:also|just|now|currently|recently|already|have)\s+)*"
    r"(?:(?P<own>have|own)|bought|purchased|ordered|picked\s+up|(?P<got>got))\s+", re.I,
)
_COUNT_PHRASE = re.compile(
    r"(?P<qty>" + _COUNT_TOKEN + r")\s+"
    r"(?P<item>(?!(?:" + _CASH_WORDS + r"|and|or|for|of|at|to|in|during|that|from|recently|dozen|"
    r"more\s+(?:at|in|from|questions?)|"
    r"(?:minutes?|hours?|days?|weeks?|months?|years?)\s+(?:ago|earlier|later|to|off|left|before|until))\b)"
    r"[a-z0-9'-]+(?:\s+(?!(?:and|or|but|with)\b|for\s+(?:[$€£]|\d|" + _CODES + r"\b)|in\s+\d{4}\b)"
    r"[a-z0-9'-]+)*)", re.I,
)
_ALTERNATIVE = re.compile(r"\s+or\b", re.I)
_SUBSET = re.compile(r"\b(?:that|which|who|whose|where|when)\b", re.I)


def _inventory(text):
    """A quantity needs a speaker and an action, including in coordinated lists."""
    if text.endswith("?"):
        return
    for verb in _INVENTORY.finditer(text):
        pos = verb.end()
        while match := _COUNT_PHRASE.match(text, pos):
            if _ALTERNATIVE.match(text, match.end()):
                break
            if pos == verb.end() and _uncertain(text[:verb.start()]):
                break
            if (number := _count_value(match["qty"])) is not None:
                action = "item" if verb["own"] else "acquisition"
                if verb["got"]:
                    action = "item" if verb["perfect"] or "have" in verb[0].lower() else "received"
                yield action, match, number, verb.start() if pos == verb.end() else pos
            link = _LINK.match(text, match.end())
            if not link:
                break
            pos = link.end()


# Activity verbs
_ACTIVITY = r"played|learned|started\s+learning|cooked|made|tried|enrolled\s+in|completed|finished|visited|built|assembled|practiced"
_EVENT_HINT = re.compile(r"\d|\b(?:" + _ACTIVITY + "|" + _QUANTITY + r")\s", re.I)
_LOWER_HINT = re.compile(_EVENT_HINT.pattern)
_ACTIVITY_VERB_RE = re.compile(
    r"\b(?:" + _ACTIVITY + r")\s+"
    r"(?P<item>[a-zA-Z0-9\s\-]+?)(?:[.,;!\n]|\s+and|\s+with|\s+at|\s+in|\s+for|$)",
    re.IGNORECASE,
)

# ISO date pattern
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})(?=\b|T\d{2}:\d{2})")


def _source_date(value):
    if isinstance(value, date):
        return value.isoformat()[:10]
    if value and (match := _DATE_RE.search(str(value))):
        try:
            return date.fromisoformat(match[1]).isoformat()
        except ValueError:
            pass
    return ""


_SPENDING = re.compile(r"\b(?:spend(?:ing)?|spent|pay|paid|costs?|expenses?|expenditure)\b", re.I)
_ARTICLE = re.compile(r"^(?:(?:and|or|also)\s+)?(?:a|an|the)\s+", re.I)
_ITEM_PRICE = re.compile(
    r"\b(?:(?P<cost>cost(?:\s+(?:me|us))?|was|were|came\s+out\s+to)(?:\s+on\s+sale)?|"
    r"for|at|costing)\s*" + _PRICE, re.I,
)
_BUY = re.compile(
    r"\b(?:bought|purchased|ordered|picked\s+up|got|won|found|received|remember getting|"
    r"(?P<rent>(?:I(?:['’]m|\s+am)|we(?:['’]re|\s+are))\s+(?:currently\s+)?renting))\b\s*", re.I,
)
_NOT_COST = re.compile(
    r"\b(?:never|not|didn['’]t|did\s+not|almost|nearly|valued|sold|resold|asking|worth|"
    r"(?:an? |my |the |our )(?:quote|offer|appraisal)|original price|the amount|"
    r"(?:budget|offer|value|asset|profit)$)\b", re.I,
)
_OTHER_OWNER = re.compile(r"\b(?:they|she|he|his|her|their|your)\b|\w['’]s\s+", re.I)
_ITEM_LEAD = re.compile(r"^(?:(?:and|also|then)\s+)?(?:(?:a|an|the|him a|her a)\s+)?", re.I)
_RELATIVE_OWNER = re.compile(r"\s+(?:(?:which|that)\s+)?(?:I|we)\s+$", re.I)
_DETERMINER = re.compile(r"\b(?:my|our|a|an|the)\s+", re.I)
_STORE = re.compile(r"(?:from|at|for|on)\b", re.I)
_MORE_ITEMS = re.compile(r"(?:,|and\b)", re.I)
_NEW_CLAUSE = re.compile(
    r"\b(?:which|who|that|(?:re)?sell(?:ing)?|offer(?:ed|ing|s)?|trade[ds]?|listed|"
    r"plan(?:ning)?|want(?:ed)?|hope[ds]?|i|we|they|he|she|you|someone)\b", re.I,
)
_AND = re.compile(r"\band\s+", re.I)
_CONJUNCTION = re.compile(r"\band\s+$", re.I)
_BUNDLE = re.compile(r"\b(?:and|or|plus)\b", re.I)
_EACH = re.compile(r"\s+(?:each|apiece|per\s+(?:unit|item))\b", re.I)


def _per_item(entry):
    return entry.quote_span[-1:].isalpha() and _EACH.search(entry.quote_span)


def _referent(text):
    """Keep the item named before the relative clause."""
    subject = _RELATIVE_OWNER.sub("", text).strip(", ")
    tail = subject.rsplit(",", 1)[-1].strip()
    if _DETERMINER.search(tail):
        subject = tail
    if " and " in subject or " around " in subject:
        return _DETERMINER.split(subject, maxsplit=1)[-1].strip()
    return _DETERMINER.split(subject)[-1].strip()


def _purchases(text, payments, statements):
    """Start at a price and examine its subject once, even in a long paragraph."""
    links = iter(payments)
    paid = next(links, None)
    for start, end in statements:
        if start >= end or text[end - 1] == "?":
            continue
        prior = False
        for match in _ITEM_PRICE.finditer(text, start, end):
            if not (price := _price(match)):
                continue
            # A verified "paid $5 for X" can introduce "and bought Y for $10".
            while paid and paid[1] <= match.start():
                if paid[0] >= start:
                    start, prior = paid[1], True
                paid = next(links, None)
            left, start = start, match.end()
            before = text[left:match.start()].strip()
            linked, prior = prior, False
            if not before or _uncertain(before) or _NOT_COST.search(before):
                continue
            item = before.strip(", ")
            if match["cost"]:
                item = item.rsplit(",", 1)[-1].strip()
                if item.lower() in {"which", "that"} and "," in before:
                    item = _referent(before.rsplit(",", 1)[0])
                elif _OTHER_OWNER.search(item):
                    continue
            elif buy := _BUY.search(before):
                lead = before[:buy.start()]
                if lead and not (buy["rent"] or _PAYER.search(lead) or _FOLLOW_ON.search(lead)
                                 or linked and _LINK.fullmatch(lead)):
                    continue
                # In "got X ... and got Y for $5", the price belongs to Y.
                if _AND.search(before, buy.end()):
                    for later in _BUY.finditer(before, buy.end()):
                        if not (_PAYER.search(before, 0, later.start())
                                or _CONJUNCTION.search(before, 0, later.start())):
                            buy = None
                            break
                        buy = later
                    if not buy:
                        continue
                item = before[buy.end():]
                if item and not _STORE.match(item):
                    left += text[left:match.start()].index(before) + buy.start()
                else:
                    item = _referent(lead) or item
            elif (_NEW_CLAUSE.search(item)
                  or not (linked and _MORE_ITEMS.match(before) or _ARTICLE.match(item))):
                continue
            prior = True
            yield "cost" if match["cost"] else "exp", left, match, _ITEM_LEAD.sub("", item), price


def _events(text):
    statements = tuple(_statements(text))
    receipts = ()
    if "$" in text or _PRICE_HINT.search(text):
        prices = {}
        for match in _payments(text, statements):
            if not match["estimate"] and (price := _price(match, implicit=True)):
                item = _ARTICLE.sub("", match["item"])
                prices[match.start("amount")] = ("exp_inv", match.start(), match[0], item, "purchase", *price)
        payments = [(p[1], p[1] + len(p[2])) for p in prices.values()] if prices else ()
        for kind, start, match, item, price in _purchases(text, payments, statements):
            offset = match.start("amount")
            if offset not in prices:
                each = _EACH.match(text, match.end())
                stop = each.end() if each else match.end()
                prices[offset] = (kind, start, text[start:stop].strip(), item, "purchase", *price)
        receipts = sorted(prices.values(), key=itemgetter(1)) if len(prices) > 1 else prices.values()
        yield from receipts
    for match in _ACTIVITY_VERB_RE.finditer(text):
        yield "act", match.start(), match[0], match["item"], "activity", "event", 1.0
    pending = iter(receipts)
    receipt = next(pending, None)
    for start, end in statements:
        if start >= end or text[end - 1] == "?":
            continue
        for action, match, count, left in _inventory(text[start:end]):
            pos = start + match.start()
            while receipt and receipt[1] + len(receipt[2]) <= pos:
                receipt = next(pending, None)
            if receipt and receipt[1] <= pos and not _BUNDLE.search(receipt[3]):
                continue  # The receipt already contains the quantity.
            yield "qty", start + left, match.string[left:match.end()], match["item"], action, "items", count


def canonical_speaker_spans(text: str, actor: str) -> tuple[tuple[str, int, int], ...]:
    """Resolve source-relative turn ranges before any retrieval window is cut."""
    actor = actor.strip().lower() or "unknown"
    if actor not in {"user", "human", "unknown"}:
        return ((actor, 0, len(text)),)
    labels = ":" in text and list(_TURN_LABEL.finditer(text))
    if not labels:
        return ((actor, 0, len(text)),)
    # Only a known author can own the unlabelled opening of a transcript.
    first = labels[0].start()
    prefix = ((actor, 0, first),) if first and actor != "unknown" else ()
    return prefix + tuple(
        (_turn_role(match), match.end(),
         labels[i + 1].start() if i + 1 < len(labels) else len(text))
        for i, match in enumerate(labels)
    )


def _user_ranges(content, get, offset):
    """Canonical actor wins over legacy fields. Validate every range before trusting any."""
    actor = str(get("actor") or get("speaker_role") or get("role") or get("speaker") or "unknown").strip().lower()
    if actor not in {"user", "human", "unknown"} or type(offset) is not int or offset < 0:
        return ()
    spans = get("speaker_spans")
    if spans is None:
        if offset:
            return ()  # A clipped line can start inside an assistant turn.
        if ":" not in content:
            return ((0, len(content)),) if actor != "unknown" else ()
        spans = canonical_speaker_spans(content, actor)
    if not isinstance(spans, (list, tuple)):
        return ()
    ranges = []
    cursor = offset
    for span in spans:
        if not isinstance(span, (list, tuple)) or len(span) != 3:
            return ()
        role, start, end = span
        if (not isinstance(role, str) or type(start) is not int or type(end) is not int
                or not cursor <= start <= end <= offset + len(content)):
            return ()
        cursor = end
        if role in {"user", "human"} and start < end:
            ranges.append((start, end))
    return ranges


def _normalize_text(text: str) -> str:
    """Normalize text for consistent canonical entity matching."""
    return " ".join(unicodedata.normalize("NFKC", text).split()).strip()


def _item_pattern(term: str) -> re.Pattern[str]:
    """Inflect the final noun only. Tea must never match steaks."""
    head, _, last = term.lower().rpartition(" ")
    noun = singular_noun(last)
    if len(last) == 3 and last.endswith("s") and not last.endswith(("ss", "us", "is", "as")):
        noun = last[:-1]  # Short product abbreviations, e.g. CDs.
    if last != noun:
        other = noun
    elif noun.endswith(("s", "x", "z", "ch", "sh")):
        other = noun + "es"
    elif len(noun) > 1 and noun.endswith("y") and noun[-2] not in "aeiou":
        other = noun[:-1] + "ies"
    else:
        other = noun + "s"
    prefix = re.escape(head) + r"\s+" if head else ""
    return re.compile(rf"(?<!\w){prefix}(?:{re.escape(last)}|{re.escape(other)})(?!\w)", re.I)


def _match_items(terms):
    if len(terms) == 1:
        return _item_pattern(terms[0]).search
    patterns = tuple(_item_pattern(w) for w in terms)
    return lambda entity: next((m for pattern in patterns if (m := pattern.search(entity))), None)


_QUERY_PREFIX = re.compile(
    r"\b(?:(?:spend(?:ing)?|spent|paid|pay|expenses?|expenditure)\s+(?:on|for)|"
    r"bought|(?:cost|count|number|frequency)\s+of|how many)\s+"
)
_COST_SUBJECT = re.compile(r"\b(?:did|does)\s+(?:the|a|an|my|our)\s+(.+?)\s+cost\b")
_QUERY_DET = re.compile(r"^(?:the|a|an|my|our|those|these)\s+")
_QUERY_ACTION = re.compile(
    r"\s+(?:do|did|have)\s+(?:i|we)\s+(?:(?P<own>own|have)|buy|bought|purchase[ds]?|order(?:ed)?|(?P<got>get)|pick up)$"
)
_ITEM_DETAIL = re.compile(r"\s+(?:for|from|at|in|on|with|that|which|waiting|to|about|named|called)\b", re.I)
_OTHER_PAYER = re.compile(r"\b(?:did|do|have|has)\s+(?:he|she|they|you)\b")


_LEADING_PURCHASE = re.compile(
    r"^(?:(?:and|or|also)\s+)?(?:i\s+)?(?:bought|purchased|ordered|picked\s+up|paid\s+(?:for)?|spent\s+(?:on)?)\s+",
)
_LEADING_MODIFIER = re.compile(r"^(?:a|an|the|my|our|some|new)\s+")
_POSSESSIVE_OR_PUNCTUATION = re.compile(r"['’]s\b|[^\w\s\-]")


def _normalize_entity(entity: str) -> str:
    """Normalize purchase phrasing, possessives and punctuation for deduplication."""
    name = entity.lower().strip()
    if name.isalnum():
        return name
    if " " in name:
        name = _LEADING_MODIFIER.sub("", _LEADING_PURCHASE.sub("", name))
    return " ".join(_POSSESSIVE_OR_PUNCTUATION.sub("", name).split())


@dataclass(frozen=True, slots=True)
class EventLedgerEntry:
    """An atomic verified user event, item, purchase, or activity in the ledger."""

    entry_id: str
    session_id: str
    session_date: str
    event_date: str | None
    speaker_role: str
    action: str  # "purchase" for receipts, "acquisition" without a price, "item" for holdings
    entity: str  # Clean display entity name
    canonical_key: str  # Deduplication key (normalized_entity + temporal_window)
    value: float | None  # Monetary cost or numeric count
    unit: str | None  # "USD", "items", "hours", etc.
    category_tags: tuple[str, ...]
    is_borderline: bool
    borderline_reason: str | None
    evidence_cid: str
    quote_span: str
    quote_start: int = 0  # Character offset in the original source, including any window offset.

    def to_dict(self) -> dict[str, Any]:
        # All declared fields are immutable. Preserve deep export for extended records.
        if type(self) is not EventLedgerEntry or not isinstance(self.category_tags, tuple):
            return asdict(self)
        return {name: getattr(self, name) for name in EventLedgerEntry.__slots__}


@dataclass(frozen=True, slots=True)
class SetAggregationResult:
    """Decisive dual-set aggregation result over ledger entries."""

    query: str
    target_category: str
    total_entries_found: int
    strict_entries: tuple[EventLedgerEntry, ...]
    borderline_entries: tuple[EventLedgerEntry, ...]
    strict_count: int
    inclusive_count: int
    strict_sum: float | None
    inclusive_sum: float | None
    unit: str | None
    synthesis_text: str

    @property
    def answer_count(self):
        """Keep the receipt count separate from the number of items on those receipts."""
        return _quantity_total(self.strict_entries) if _count_action(self.query) else self.strict_count

    def to_dict(self) -> dict[str, Any]:
        if type(self) is not SetAggregationResult:
            return asdict(self)
        row = {name: getattr(self, name) for name in SetAggregationResult.__slots__}
        for key in ("strict_entries", "borderline_entries"):
            row[key] = tuple(entry.to_dict() for entry in row[key])
        return row


# Category taxonomy rules mapping target categories to strict vs borderline keywords.
# Empty: the previous table was tuned on benchmark questions; without an entry the
# category comes from the query and every match counts as strict.
_TAXONOMY: dict[str, dict[str, tuple[tuple[str, ...], tuple[str, ...], str]]] = {}


def _money_unit(entry):
    if entry.value is not None and entry.unit:
        return entry.unit if entry.unit in _SYMBOL else _CURRENCY.get(entry.unit.lower())
    return None


def _observation_key(entry, name=None):
    if name is None:
        name = _normalize_entity(entry.entity)
    if entry.action == "purchase":
        if " " in name and (match := _COUNT_PHRASE.fullmatch(name)):
            return f"{_count_value(match['qty'])} {match['item']}"
        return name
    if entry.action == "acquisition":
        return f"{entry.value} {name}"
    if entry.action == "item":
        return f"item:{name}:{entry.event_date}:{entry.value}"
    return f"{entry.action}:{name}"


def _count_action(query):
    if action := _QUERY_ACTION.search(_normalize_text(query).lower().rstrip(" ?.!")):
        if action["got"]:
            return "received"
        return "item" if action["own"] else "acquisition"


def _quantity(entry):
    if entry.unit == "items":
        return int(entry.value)
    if entry.entry_id.startswith("cost_") and not _BUY.search(entry.quote_span):
        return None
    if match := _COUNT_PHRASE.match(entry.entity):
        return _count_value(match["qty"])
    last = entry.entity.rsplit(maxsplit=1)[-1]
    if singular_noun(last) != last.lower():
        return None
    return 1


def _quantity_total(entries):
    return sum(_quantity(entry) for entry in entries)


def _item_matches(entry, action, primary, spending):
    match = primary(entry.entity)
    if not match or not (action or spending):
        return match
    if action:
        if action == "item" or entry.action == "item":
            if entry.action != action:
                return False
        elif entry.action not in ("acquisition", "purchase", action):
            return False
    if " " in entry.entity:
        if action and _SUBSET.search(entry.entity, match.end()):
            return False
        if bundle := _BUNDLE.search(entry.entity):
            return not action and match.start() < bundle.start() < match.end()
        # Two boxes of lamps establish a box count. They do not give a lamp count.
        if " of " in entry.entity[:match.start()].lower() or _ITEM_DETAIL.search(entry.entity, 0, match.start()):
            return False
        if match.end() < len(entry.entity) and not entry.entity[match.end():].lower().startswith(" of "):
            if not _ITEM_DETAIL.match(entry.entity, match.end()):
                return False
    return not (action or _per_item(entry)) or _quantity(entry) is not None


def _current_holdings(entries):
    """Do not add snapshots of the same holding. Decline conflicting undated counts."""
    current = {}
    for entry in entries:
        name = _normalize_entity(entry.entity)
        when = entry.event_date or "", bool(re.search(r"\b(?:now|currently)\b", entry.quote_span, re.I))
        prior = current.get(name)
        if not prior or when > prior[0]:
            current[name] = when, entry
        elif when == prior[0] and (not prior[1] or prior[1].value != entry.value):
            current[name] = when, None
    return [e for _, e in current.values()] if all(e for _, e in current.values()) else []


def _cents(value):
    # Below 2**45, scaling a two-decimal price by 100 loses less than half a cent.
    if abs(value) < 2**45:
        return round(value * 100)
    from fractions import Fraction
    return round(Fraction(str(value)) * 100)


def _total(entries, unit):
    if unit not in _SYMBOL:
        return sum(e.value for e in entries if e.value is not None)
    cents = 0
    for entry in entries:
        if _money_unit(entry) != unit:
            continue
        count = _quantity(entry) if _per_item(entry) else 1
        if count is None or not math.isfinite(entry.value):
            return None
        cents += _cents(entry.value) * count
    try:
        total = cents / 100
    except OverflowError:
        return None
    return total if _cents(total) == cents else None


def _money(unit, amount):
    if abs(amount) >= 2**45:
        from decimal import Decimal
        amount = Decimal(str(amount))
    return f"{_SYMBOL[unit]}{amount:.2f}"


def _item_list(entries):
    items = []
    for entry in entries:
        item = entry.entity
        if unit := _money_unit(entry):
            each = " each" if _per_item(entry) else ""
            item += f" ({_money(unit, entry.value)}{each})"
        items.append(item)
    if len(items) <= 2:
        return " and ".join(items)
    return f"{', '.join(items[:-1])}, and {items[-1]}"


class _Observations:
    """Index multiple observations of one item without rescanning its full history."""

    __slots__ = ("prices", "pending", "by_window", "by_value")

    def __init__(self, first, index):
        self.prices = {}
        self.pending = []
        if code := _money_unit(first):
            self.prices[code] = {round(first.value, 2): index}
        else:
            self.pending.append(index)
            self.by_window = {first.canonical_key: index}
            self.by_value = {first.value: index}

    def slot(self, entry, rows):
        if code := _money_unit(entry):
            # Prices supersede unpriced mentions in insertion order.
            if self.pending and not self.prices:
                self.pending.reverse()
                self.by_window.clear()
                self.by_value.clear()
            if code not in self.prices:
                self.prices[code] = {}
            prices = self.prices[code]
            amount = round(entry.value, 2)
            index = prices.get(amount)
            if index is None:
                index = self.pending.pop() if self.pending else len(rows)
                prices[entry.value if amount == entry.value else amount] = index
                return index
        elif self.prices:
            return None
        else:
            index = min(self.by_window.get(entry.canonical_key, len(rows)),
                        self.by_value.get(entry.value, len(rows)))
            if index == len(rows):
                self.pending.append(index)
                self.by_window[entry.canonical_key] = self.by_value[entry.value] = index
                return index
        prior = rows[index]
        if len(entry.quote_span) <= len(prior.quote_span):
            return None
        if not code and (prior.canonical_key != entry.canonical_key or prior.value != entry.value):
            # A fuller quote can replace one match and share a value with a later row.
            self.by_window.clear()
            self.by_value.clear()
            for i in reversed(self.pending):
                row = entry if i == index else rows[i]
                self.by_window[row.canonical_key] = self.by_value[row.value] = i
        return index


class EventLedger:
    """Extracts, deduplicates, and aggregates multi-session user events and items."""

    def __init__(self, entries: Sequence[EventLedgerEntry] = ()) -> None:
        self._entries: list[EventLedgerEntry] = list(entries)

    @property
    def entries(self) -> tuple[EventLedgerEntry, ...]:
        return tuple(self._entries)

    def add_entry(self, entry: EventLedgerEntry) -> None:
        self._entries.append(entry)

    def extract_from_evidence(
        self,
        evidence_rows: Sequence[Mapping[str, Any] | Any],
    ) -> list[EventLedgerEntry]:
        """Extract user event, purchase, count, and activity candidates from evidence rows."""
        batch = self._deduplicate(self._candidates(evidence_rows))
        if self._entries and batch:
            merged = ((_observation_key(e), e) for e in chain(self._entries, batch))
            self._entries = self._deduplicate(merged)
        elif batch:
            self._entries = batch.copy()
        return batch

    def _candidates(self, rows) -> Iterator[tuple[str, EventLedgerEntry]]:
        for row in rows:
            get = row.get if isinstance(row, Mapping) else lambda key, default=None: getattr(row, key, default)
            content = str(get("content") or "")
            # Lowercasing once is cheaper on ordinary prose. Keep the full Unicode
            # match for case equivalents like long s and dotted I.
            if "$" not in content and not (_LOWER_HINT.search(content.lower()) if content.isascii()
                                           else _EVENT_HINT.search(content)):
                continue
            offset = get("content_start", 0)
            ranges = _user_ranges(content, get, offset)
            if not ranges:
                continue
            recorded = _source_date(get("created_at") or get("valid_from"))
            for start, end in ranges:
                text = content[start - offset:end - offset]
                body = text.lstrip()
                yield from self._extract_from_text(
                    body.rstrip(), str(get("session_id") or ""), recorded, str(get("cid") or ""),
                    start + len(text) - len(body),
                )

    def _extract_from_text(
        self,
        text: str,
        session_id: str,
        session_date: str,
        evidence_cid: str,
        source_start: int = 0,
    ) -> Iterator[tuple[str, EventLedgerEntry]]:
        """Extract candidate items, purchases, and activities from a user utterance."""
        event_date = ("-" in text and _source_date(text)) or session_date
        month = event_date[:7] or "nodate"
        for kind, start, quote, item, action, unit, value in _events(text):
            entity = _normalize_text(item)
            if len(entity) < 2:
                continue
            key = _normalize_entity(entity)
            position = source_start + text.index(quote, start)
            entry = EventLedgerEntry(
                entry_id=f"{kind}_{evidence_cid}_{position}", quote_start=position,
                session_id=session_id, session_date=session_date, event_date=event_date,
                speaker_role="user", action=action, entity=entity,
                canonical_key=f"{key}_{month}",
                value=value, unit=unit, category_tags=self._tag_entity(entity),
                is_borderline=False, borderline_reason=None,
                evidence_cid=evidence_cid, quote_span=quote,
            )
            yield _observation_key(entry, key), entry

    def _tag_entity(self, entity: str) -> tuple[str, ...]:
        """Attach domain tags to an entity based on taxonomy keywords."""
        if not _TAXONOMY:
            return ()
        return tuple(
            name for name, tax in _TAXONOMY.items()
            if any(_item_pattern(word).search(entity)
                   for word in chain(tax["aliases"][0], *tax["rules"][:2]))
        )

    @staticmethod
    def _deduplicate(entries: Iterable[tuple[str, EventLedgerEntry]]) -> list[EventLedgerEntry]:
        """Preserve first occurrence order. Prefer a price, then the fuller quote."""
        # Allocate an index only for names with multiple observations.
        positions = {}
        result = []
        for name, entry in entries:
            group = positions.get(name)
            if group is None:
                positions[entry.entity if name == entry.entity else name] = len(result)
                result.append(entry)
                continue
            if isinstance(group, int):
                prior = result[group]
                if prior.value == entry.value and prior.unit == entry.unit:
                    if len(prior.quote_span) < len(entry.quote_span):
                        result[group] = entry
                    continue
                group = positions[name] = _Observations(prior, group)
            index = group.slot(entry, result)
            if index == len(result):
                result.append(entry)
            elif index is not None:
                result[index] = entry
        return result

    def _resolve_target_category(
        self, query: str, explicit_cat: str | None = None
    ) -> str:
        """Infer target category from query if not explicitly passed."""
        if explicit_cat and explicit_cat.strip():
            return explicit_cat.strip().lower()
        text = _normalize_text(query).lower().rstrip(" ?.!")
        for name, tax in _TAXONOMY.items():
            if any(_item_pattern(word).search(text) for word in chain(tax["aliases"][0], tax["rules"][0])):
                return name
        if cost := _COST_SUBJECT.search(text):
            return cost[1]
        if start := _QUERY_PREFIX.search(text):
            return _QUERY_DET.sub("", _QUERY_ACTION.sub("", text[start.end():]))
        return "items"

    def aggregate(
        self,
        query: str,
        target_category: str | None = None,
    ) -> SetAggregationResult:
        """Perform dual strict vs. inclusive set aggregation over ledger entries."""
        category = self._resolve_target_category(query, target_category)

        strict_entries: list[EventLedgerEntry] = []
        borderline_entries: list[EventLedgerEntry] = []

        tax = _TAXONOMY.get(category)
        strict, borderline, reason = tax["rules"] if tax else ((category,), (), "")
        primary = _match_items(strict)
        secondary = _match_items(borderline) if borderline else None
        spending = _SPENDING.search(query)
        action = None if spending else _count_action(query)
        # This ledger describes user actions. It cannot answer for another payer.
        for entry in (() if _OTHER_PAYER.search(query) else self._entries):
            if spending and not _money_unit(entry):
                continue
            if secondary and secondary(entry.entity):
                borderline_entries.append(replace(entry, is_borderline=True, borderline_reason=reason))
            elif category in entry.category_tags or _item_matches(entry, action, primary, spending):
                strict_entries.append(entry)

        if action == "item":
            strict_entries = _current_holdings(strict_entries)
        strict_count = len(strict_entries)
        inclusive_count = strict_count + len(borderline_entries)

        # The public totals represent one unit. Mixed currencies keep
        # their own subtotals without implying an exchange rate.
        combined = strict_entries + borderline_entries if borderline_entries else strict_entries
        currencies = dict.fromkeys(c for e in combined if (c := _money_unit(e)))
        unit = next(iter(currencies), "items") if len(currencies) <= 1 else None

        strict_sum = inclusive_sum = None
        if unit and any(e.value is not None for e in combined):
            strict_sum = _total(strict_entries, unit)
            inclusive_sum = _total(combined, unit) if borderline_entries else strict_sum

        if action and strict_entries and not borderline_entries:
            verb = {"item": "have", "acquisition": "bought", "received": "got"}[action]
            synthesis_text = f"You {verb} {_quantity_total(strict_entries)} {category}."
        elif not combined:
            synthesis_text = f"No records found for {category} in your history."
        elif unit is None:
            totals = {c: _total(combined, c) for c in currencies}
            synthesis_text = ""
            if None not in totals.values():
                amounts = ", ".join(_money(c, v) for c, v in totals.items())
                synthesis_text = f"Totals for {category} by currency are {amounts}. {_item_list(combined)}."
        elif currencies and (strict_sum is None or inclusive_sum is None):
            synthesis_text = ""  # A rounded or unrepresentable total cannot support an answer.
        else:
            strict_text = _item_list(strict_entries)
            synthesis_text = (f"You spent {_money(unit, strict_sum)} across {strict_count} {category} items"
                              if currencies else f"You have {strict_count} {category} items")
            synthesis_text += f": {strict_text}."
            if borderline_entries:
                overall = f"{inclusive_count} items"
                if currencies:
                    overall = f"{_money(unit, inclusive_sum)} across {overall}"
                synthesis_text += f" Including {_item_list(borderline_entries)}, the total is {overall}."

        return SetAggregationResult(
            query=query,
            target_category=category,
            total_entries_found=inclusive_count,
            strict_entries=tuple(strict_entries),
            borderline_entries=tuple(borderline_entries),
            strict_count=strict_count,
            inclusive_count=inclusive_count,
            strict_sum=strict_sum,
            inclusive_sum=inclusive_sum,
            unit=unit,
            synthesis_text=synthesis_text,
        )
