"""Cycle-free temporal expression resolution and write-time anchor helpers."""

from __future__ import annotations

import calendar
import re
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from mnemosyne.text import NATIVE

_TEMPORAL_INTERVENING_MODS = frozenset((
    "other", "single", "alternate", "alternating", "first", "second", "third", "fourth", "fifth",
    "sixth", "seventh", "eighth", "ninth", "tenth", "last", "next", "past", "previous", "following",
    "coming", "early", "mid", "late", "entire", "whole", "full", "one", "two", "three", "four",
    "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
    "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty",
    "hundred", "few", "several", "couple", "pair", "many", "multiple", "half",
))
_WEEKDAY_NIGHT_TITLE_FOLLOWS = frozenset((
    "lights", "live", "fever", "football", "special", "show", "movie", "movies", "game", "games",
    "club", "series", "edition", "massacre", "news", "report", "reports", "broadcast", "program",
    "programme", "hour", "update", "briefing", "roundup", "review", "journal", "magazine", "digest",
    "comedy", "cinema", "concert", "opera", "fights", "boxing", "hockey", "baseball", "basketball",
    "soccer", "countdown", "sports", "talk", "replay", "lineup",
))

_SMALL_CARDINALS = tuple((
    "zero one two three four five six seven eight nine ten eleven twelve "
    "thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
).split())
_NUMBER_WORDS = {word: n for n, word in enumerate(_SMALL_CARDINALS) if n}
_NUMBER_WORDS.update(a=1, an=1, couple=2, twenty=20, thirty=30)

# One bounded grammar for plans, dated memories and questions. A match may
# never start at "one" inside "twenty-one days ago" or "5" inside "2.5".
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_COUNTS = {**_NUMBER_WORDS, "zero": 0, **{w: 10 * n for n, w in enumerate(_TENS, 2)}}
_ONES = "(?:" + "|".join(_SMALL_CARDINALS[1:10]) + ")"
_BELOW_HUNDRED = rf"(?:{'|'.join(_SMALL_CARDINALS[1:])}|(?:{'|'.join(_TENS)})(?:(?:[-‐‑]|\s+){_ONES})?)"
_NUMBER = rf"(?:\d+|(?:a|{_ONES})\s+hundred(?:\s+(?:and\s+)?{_BELOW_HUNDRED})?|{_BELOW_HUNDRED}|zero|an?)"
_RELATIVE_COUNT = rf"(?:a\s+couple(?:\s+of)?|{_NUMBER})"


_COUNT_ENDS = _COUNTS.keys() | {"hundred", "of"}


def _partial_count(text: str, start: int) -> bool:
    """Reject the tail of a decimal, fraction, range or longer number."""
    if not start:
        return False
    prev = text[start - 1]
    if prev in "-‐‑‒–—":
        # A dash can also join a name to a date ("I saw Ana—a week ago").
        if start < 2 or not text[start - 2].isalpha():
            return True
        left = text[max(0, start - 16):start - 1].lower().rsplit(None, 1)[-1]
        return left in _COUNTS or left.endswith(("ty", "hundred"))
    if not prev.isspace():
        return prev in "+−/" or (prev in ".,:" and start > 1 and text[start - 2].isdecimal())
    words = text[max(0, start - 80):start].lower().rsplit(None, 2)
    if not words:
        return False
    if len(words) > 1 and words[-1] in {"to", "or", "-", "–", "—", "/"}:
        return words[-2].isdecimal() or words[-2] in _COUNTS
    if len(words) > 1 and words[-1] == "and":
        words.pop()  # "May 19, 2024 and three days later" starts a new reference
    return words[-1] in {"hundred", "thousand", "million"} or (
        words[-1][-1] in "-–—/" and words[-1][:-1].isdecimal()
    )


_WEEKDAY_NAMES = tuple("monday tuesday wednesday thursday friday saturday sunday".split())
_WEEKDAY_MAP = {key: i for i, name in enumerate(_WEEKDAY_NAMES) for key in (name, name[:3])}
_WEEKDAY_MAP.update(tues=1, thur=3, thurs=3)
_MONTH_NAMES = tuple("january february march april may june july august september october november december".split())
_MONTH_MAP = {key: i for i, name in enumerate(_MONTH_NAMES, 1) for key in (name, name[:3])}
_MONTH_MAP["sept"] = 9

# A period within "Feb. 29" must not split the words from their date.
_SHORT_MONTHS = "|".join(name[:3] for name in _MONTH_NAMES if name != "may")
_SENTENCE_BREAK = (r"(?<=[.!?])(?!(?i:(?<=\b(?:" + _SHORT_MONTHS + r")\.)|(?<=\bsept\.))[ \t]+\d)\s+")


# Bump when resolution rules change so stores recompute persisted anchor and interval text once.
TEMPORAL_ANCHOR_VERSION = 6

# Group each base verb with its irregular past and participle forms.
_IRREGULAR_PAST_TO_BASE = {
    form: base
    for base, *forms in (
        ("sleep", "slept"), ("swim", "swam", "swum"), ("fly", "flew", "flown"), ("buy", "bought"),
        ("teach", "taught"), ("catch", "caught"), ("write", "wrote", "written"), ("eat", "ate", "eaten"),
        ("run", "ran"), ("sing", "sang", "sung"), ("drink", "drank", "drunk"), ("wake", "woke", "woken"),
        ("drive", "drove", "driven"), ("ride", "rode", "ridden"), ("break", "broke", "broken"),
        ("choose", "chose", "chosen"), ("steal", "stole", "stolen"), ("throw", "threw", "thrown"),
        ("draw", "drew", "drawn"), ("grow", "grew", "grown"), ("know", "knew", "known"),
        ("sell", "sold"), ("build", "built"), ("send", "sent"), ("stand", "stood"), ("keep", "kept"),
        ("hold", "held"), ("begin", "began", "begun"), ("hear", "heard"), ("pay", "paid"),
        ("forgive", "forgave", "forgiven"), ("forget", "forgot", "forgotten"), ("dig", "dug"),
        ("give", "gave", "given"), ("take", "took", "taken"), ("speak", "spoke", "spoken"),
        ("wear", "wore", "worn"), ("tear", "tore", "torn"), ("freeze", "froze", "frozen"),
        ("shake", "shook", "shaken"), ("hide", "hid", "hidden"), ("bite", "bitten"),
        ("fall", "fell", "fallen"), ("blow", "blew", "blown"), ("ring", "rang", "rung"),
        ("rise", "risen"), ("sink", "sank", "sunk"), ("sweep", "swept"), ("swing", "swung"),
        ("lend", "lent"), ("mean", "meant"), ("strike", "struck"), ("stick", "stuck"), ("hang", "hung"),
        ("light", "lit"), ("spend", "spent"), ("bring", "brought"), ("win", "won"), ("lose", "lost"),
        ("meet", "met"), ("sit", "sat"), ("make", "made"), ("come", "came"), ("shine", "shone"),
        ("swear", "swore", "sworn"), ("fight", "fought"), ("seek", "sought"), ("feed", "fed"),
        ("bleed", "bled"), ("flee", "fled"), ("speed", "sped"), ("bend", "bent"), ("creep", "crept"),
        ("weep", "wept"), ("kneel", "knelt"), ("deal", "dealt"), ("dream", "dreamt"), ("leap", "leapt"),
        ("burn", "burnt"), ("learn", "learnt"), ("spill", "spilt"), ("spoil", "spoilt"),
        ("smell", "smelt"), ("shrink", "shrank", "shrunk"), ("stink", "stank", "stunk"),
        ("slide", "slid"), ("spin", "spun"), ("spring", "sprang", "sprung"), ("sting", "stung"),
        ("string", "strung"), ("weave", "wove", "woven"), ("tread", "trod", "trodden"),
        ("forbid", "forbade", "forbidden"), ("arise", "arose", "arisen"), ("awake", "awoke", "awoken"),
        ("become", "became"), ("overcome", "overcame"), ("understand", "understood"),
        ("withstand", "withstood"), ("undertake", "undertook", "undertaken"),
        ("withdraw", "withdrew", "withdrawn"), ("mistake", "mistook", "mistaken"), ("cling", "clung"),
        ("fling", "flung"), ("sling", "slung"), ("wring", "wrung"), ("strive", "strove"),
        ("lay", "laid"), ("feel", "felt"), ("wind", "wound"),
    )
    for form in forms
}


def _past_forms(words: str, **extra: str) -> dict[str, str]:
    """Each retrieval path opts into its own vocabulary and exceptions."""
    return {word: extra[word] if word in extra else _IRREGULAR_PAST_TO_BASE[word] for word in words.split()}


_CLAUSE_FINITE_PAST_VERBS = frozenset(
    {
        "went", "got", "bought", "sold", "met", "slept", "ran", "swam", "sang", "drank", "taught",
        "caught", "brought", "won", "broke", "chose", "spoke", "wore", "stole", "threw", "drew", "grew",
        "knew", "fell", "felt", "kept", "built", "sent", "stood", "sat", "held", "began", "came",
        "heard", "told", "said", "woke", "forgot", "hid", "shook", "rang", "sank", "tore", "blew",
        "froze", "lent", "meant", "rose", "swept", "swung", "understood", "flew", "drove", "rode",
        "paid", "spent", "took", "gave", "saw", "ate", "wrote", "made", "did", "was", "were", "had",
        "left", "lost", "found", "shot", "ground", "wound", "bore", "bit",
    }
)

_WEEKDAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

_CALENDAR_UNIT = r"(?:days?|weeks?|months?|years?)"
_REL_AGO_RE = re.compile(
    rf"\b(?=\w)(?P<num>{_RELATIVE_COUNT})\s+(?P<unit>{_CALENDAR_UNIT})\s+(?P<dir>ago|earlier|before\s+that|prior)\b", re.I,
)
_REL_AHEAD_RE = re.compile(
    rf"\b(?=\w)(?:in\s+(?P<in_num>{_RELATIVE_COUNT})\s+(?P<in_unit>{_CALENDAR_UNIT})"
    rf"|(?P<lat_num>{_RELATIVE_COUNT})\s+(?P<lat_unit>{_CALENDAR_UNIT})\s+(?:later|afterwards?|after(?:\s+that)?))\b", re.I,
)
_YESTERDAY_TOMORROW_RE = re.compile(
    r"\b(?P<kw>(?:the\s+)?day\s+before\s+yesterday|(?:the\s+)?day\s+after\s+tomorrow|yesterday|tomorrow)\b",
    re.IGNORECASE,
)
_LAST_NEXT_WEEKDAY_RE = re.compile(
    r"\b(?P<mod>this\s+past|last|this\s+coming|next|this)\s+"
    r"(?P<wd>Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
    re.IGNORECASE,
)
_LAST_WEEK_MONTH_RE = re.compile(
    r"\b(?P<mod>last|this\s+past)\s+(?P<unit>week|weekend|month|year)\b",
    re.IGNORECASE,
)
_DAY_DEICTIC_RE = re.compile(
    r"\b(?P<kw>last\s+night(?!\s+of\b)|tonight|earlier\s+today|this\s+(?:morning|afternoon|evening))\b",
    re.IGNORECASE,
)
# Future orientation in the words before a date; the last branch is a copula governing it ("is on").
_FUTURE_CUE_RE = re.compile(
    r"\b(?:will|going\s+to|plan(?:ning)?\s+to|scheduled\s+for|this\s+coming|upcoming|due(?!\s+to\b)|booked\s+for)\b"
    r"|'ll\b|\b(?:is|are|'s)\s+(?:(?:due|scheduled|set)\s+)?(?:on|for)\s+$",
    re.IGNORECASE,
)
_ON_WEEKDAY_RE = re.compile(
    r"\bon\s+(?P<wd>Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
    re.IGNORECASE,
)
_MONTH_NAME_DATE_RE = re.compile(
    r"(?:\b(?P<full_month>January|February|March|April|May|June|July|August|September|October|November|December)\s+"
    r"(?P<f_day>\d{1,2})(?:st|nd|rd|th)?(?:(?:,\s*|\s+(?!(?:19|20)\d{2}\s+(?-i:[a-z])))(?P<f_year>(?:19|20)\d{2}))?\b"
    r"|\b(?:(?P<ab_prep>on|since|from|until|by|before|after|around)\s+)?(?P<ab_month>Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+"
    r"(?P<ab_day>\d{1,2})(?P<ab_ord>st|nd|rd|th)?(?:(?:,\s*|\s+(?!(?:19|20)\d{2}\s+(?-i:[a-z])))(?P<ab_year>(?:19|20)\d{2}))?\b)",
    re.IGNORECASE,
)
# Day-first twin of _MONTH_NAME_DATE_RE ("3 October", "the 3rd of October, 2026"). Same group names so
# one loop reads both. Case-sensitive months keep "5 may" (modal) and other lowercase words out.
_DAY_MONTH_DATE_RE = re.compile(
    r"\b(?:[Tt]he\s+)?(?:"
    r"(?P<f_day>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?"
    r"(?P<full_month>January|February|March|April|May|June|July|August|September|October|November|December)\b"
    r"(?:,?\s+(?P<f_year>(?:19|20)\d{2})\b)?"
    r"|(?P<ab_day>\d{1,2})(?P<ab_ord>st|nd|rd|th)?\s+(?:of\s+)?"
    r"(?P<ab_month>Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b\.?"
    r"(?:,?\s+(?P<ab_year>(?:19|20)\d{2})\b)?"
    r")"
)
_ISO_OR_SLASH_DATE_RE = re.compile(
    r"(?:(?<![\w/-])(?P<iso_y>\d{4})-(?P<iso_m>0[1-9]|1[0-2])-(?P<iso_d>0[1-9]|[12]\d|3[01])\b(?![/-]\d)"
    r"|\b(?P<sl_pre>on\s+|since\s+|from\s+|around\s+|by\s+)(?P<sl_m>0?[1-9]|1[0-2])/(?P<sl_d>0?[1-9]|[12]\d|3[01])(?:/(?P<sl_y>\d{4}|\d{2}))?\b(?![\d/]))",
    re.IGNORECASE,
)
# An explicit year disambiguates lower-case month names in day-first text.
# Keep the stricter yearless anchor grammar above for phrases like "5 may change".
_MONTH_WORD = "(?:" + "|".join(_MONTH_NAMES) + "|(?:" + _SHORT_MONTHS + r"|sept)(?:\.(?=[ \t]))?)"
_WRITTEN_DAY = (
    r"\b(?:(?P<md_name>" + _MONTH_WORD + r")\s+(?P<md_num>\d{1,2})(?:st|nd|rd|th)?"
    r"|(?:the\s+)?(?P<dm_num>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<dm_name>" + _MONTH_WORD + r"))"
)
_WRITTEN_YEAR = r"(?:,\s*|\s+)(?P<cal_year>\d{4})"
_DATED_DAY = re.compile(_WRITTEN_DAY + _WRITTEN_YEAR + r"\b", re.I)


def _named_day(match: re.Match[str]) -> date:
    month = (match["md_name"] or match["dm_name"]).translate(_DATE_FOLD).lower().rstrip(".")
    return date(int(match["cal_year"]), _MONTH_MAP[month], int(match["md_num"] or match["dm_num"]))


# Numeric dates that are unambiguous without a language: YYYY/MM/DD, day-first DD.MM.YYYY,
# D/M/YYYY or M/D/YYYY (decided below), and YYYY年M月D日. No YYYY.MM.DD: CalVer versions use it.
# Match the entire date even when impossible. An invalid day may not
# fall through to a bare year or an unrelated clock time.
_NUMERIC_DATE_TOKEN = (
    r"(?:(?<![\w/])(?:19|20)\d{2}/\d{1,2}/\d{1,2}(?![\w/])"
    r"|(?<![\w.])\d{1,2}\.\d{1,2}\.(?:19|20)\d{2}(?!\d|\.\d)"
    r"|(?<![\w/])\d{1,2}/\d{1,2}/(?:19|20)\d{2}(?![\w/])"
    r"|(?<!\d)(?:19|20)\d{2}年\d{1,2}月\d{1,2}日)"
)
_NUMERIC_DATE_FORMS_RE = re.compile(_NUMERIC_DATE_TOKEN)


def _numeric_date(text: str) -> tuple[date, bool] | None:
    """Return a candidate and whether swapping month and day also works."""
    a, b, c = map(int, re.findall(r"\d+", text))
    ambiguous = False
    if a >= 1900:
        y, mo, d = a, b, c
    elif "." in text or a > 12:
        y, mo, d = c, b, a
    else:
        y, mo, d = c, a, b
        ambiguous = b <= 12 and a != b
    try:
        return date(y, mo, d), ambiguous
    except ValueError:
        return None


def to_iso_numeric_dates(text: str) -> str:
    """Rewrite unambiguous numeric dates in ``text`` to ``YYYY-MM-DD``; leave everything else."""

    def _sub(m: re.Match[str]) -> str:
        parsed = _numeric_date(m[0])
        return parsed[0].isoformat() if parsed and not parsed[1] else m.group(0)

    return _NUMERIC_DATE_FORMS_RE.sub(_sub, text)


# Yearless CJK M月D日; the full YYYY年M月D日 form is _NUMERIC_DATE_FORMS_RE's.
_CJK_MONTH_DAY_RE = re.compile(r"(?<![\d年])(?P<cj_m>0?[1-9]|1[0-2])月(?P<cj_d>0?[1-9]|[12]\d|3[01])日")
# Closed table of non-English day words that collide with nothing: yesterday-type words on both
# sides, the unambiguous tomorrow words (offset > 0) on the write side only. Left out on purpose:
# de/nl "hier" (here), de "morgen" and es "mañana" (also "morning"), ja 明日 (names), every "today".
_FOREIGN_DAY_OFFSETS = {
    "ayer": -1, "anteayer": -2, "gestern": -1, "vorgestern": -2, "hier": -1, "ontem": -1, "ieri": -1,
    "вчера": -1, "昨天": -1, "前天": -2, "昨日": -1, "一昨日": -2, "demain": 1, "明天": 1,
}
_FOREIGN_DAY_RE = re.compile(
    # 前天 not as the tail of 以前/目前/之前... nor before 气: 目前天气 is "the current weather".
    r"(?<![\w-])(?:anteayer|ayer|vorgestern|gestern|hier|ontem|ieri|вчера|demain)(?![\w-])"
    r"|一昨日|昨天|(?<![以之目提当眼先从此事面])前天(?!气)|昨日|明天",
    re.IGNORECASE,
)
# French "hier" (yesterday) only beside a French cue: in German and Dutch it means "here".
_FRENCH_CUE_RE = re.compile(r"\b(?:j['’]ai|nous avons|qu['’]est)\b", re.IGNORECASE)


def _foreign_day_offset(m: re.Match[str], text: str) -> int | None:
    word = m.group(0).lower()
    if word == "hier" and not _FRENCH_CUE_RE.search(text):
        return None
    return _FOREIGN_DAY_OFFSETS.get(word)


def to_english_day_words(text: str, today: date) -> str:
    """Query side: the table's yesterday words become English, a yearless M月D日 the latest such ISO day not after ``today``."""

    def _day(m: re.Match[str]) -> str:
        offset = _foreign_day_offset(m, text)
        if offset is None or offset > 0:
            return m.group(0)
        return " yesterday " if offset == -1 else " the day before yesterday "

    def _month_day(m: re.Match[str]) -> str:
        try:
            d = date(today.year, int(m.group("cj_m")), int(m.group("cj_d")))
            if d > today:
                d = d.replace(year=d.year - 1)
        except ValueError:
            return m.group(0)
        return f" {d.isoformat()} "

    return _CJK_MONTH_DAY_RE.sub(_month_day, _FOREIGN_DAY_RE.sub(_day, text))


# Match whole words once for both days and periods. These are necessary
# cues only: the actual patterns check grammar, spans and case on the original.
_DATE_WORDS = re.compile(r"\w+")
_NUMERIC_CUE = re.compile(r"\d(?:/\d|-\d\d-\d\d|\.\d{1,2}\.(?:19|20)\d\d)")
_EAST_CUE = re.compile("昨|前天|明天|月|年")
# Preserve Python re.IGNORECASE equivalences and word boundaries (İ.lower() expands).
_DATE_FOLD = str.maketrans("İıſ", "iis")
_WEEKDAYS = frozenset(_WEEKDAY_NAMES)
_RELATIVE_UNITS = frozenset("day days week weeks month months year years".split())
_PERIOD_WORDS = frozenset(("week", "weekend", "month", "year"))
_CONTEXT_WORDS = _RELATIVE_UNITS | _PERIOD_WORDS | frozenset(_MONTH_MAP)
_INTERVAL_CUES = frozenset(("period", "approx", "end", "quarter", "in_month"))

# For ASCII this is exactly \w+ with no per-match regex work. A negative
# native scan skips token allocation. Dates and spans always use the grammar below.
_WORD_BREAKS = "".join(c if c.isalnum() or c == "_" else " " for c in map(chr, range(128)))
_DATE_HINTS = NATIVE.DateHints([
    *_WEEKDAYS, *_CONTEXT_WORDS, *_FOREIGN_DAY_OFFSETS,
    "yesterday", "tomorrow", "tonight", "earlier", "night", "morning", "afternoon", "evening", "ago",
]) if hasattr(NATIVE, "DateHints") else None


def _temporal_cues(text: str) -> set[str]:
    if text.isascii():
        folded = text.lower()
        if _DATE_HINTS is not None and not _DATE_HINTS(folded):
            return set()
        tokens = folded.translate(_WORD_BREAKS).split()
    else:
        folded = text.translate(_DATE_FOLD).lower()
        tokens = _DATE_WORDS.findall(folded)
    words = set(tokens)
    cues: set[str] = set()
    if not words.isdisjoint(("yesterday", "tomorrow")):
        cues.add("near")
    if (
        "tonight" in words or {"earlier", "today"} <= words or {"last", "night"} <= words
        or ("this" in words and not words.isdisjoint(("morning", "afternoon", "evening")))
    ):
        cues.add("deictic")
    if not _WEEKDAYS.isdisjoint(words):
        cues.add("weekday")
    if not words.isdisjoint(_FOREIGN_DAY_OFFSETS):
        cues.add("foreign")
    if ("/" in text or "-" in text or "." in text) and _NUMERIC_CUE.search(text):
        cues.add("numeric")
    if not text.isascii() and _EAST_CUE.search(text):
        cues.add("east")
    if "ago" in words and ("few" in words or "several" in words):
        cues.add("approx")
    if "month" in words and "end" in words:
        cues.add("end")
    if "q" in folded and re.search(r"\b(?:q[1-4]|quarter)", folded):
        cues.add("quarter")

    # A bare "may" or "day" is common prose. Check neighboring tokens
    # before running the expensive grammar over a whole conversation.
    if not _CONTEXT_WORDS.isdisjoint(words):
        for i, word in enumerate(tokens):
            if word not in _CONTEXT_WORDS:
                continue
            prev = tokens[i - 1] if i else ""
            after = tokens[i + 1] if i + 1 < len(tokens) else ""
            if word in _MONTH_MAP:
                if after[:1].isdecimal() or prev[:1].isdecimal() or prev == "of":
                    cues.add("named")
                if prev in {"in", "during"}:
                    cues.add("in_month")
            if word in _PERIOD_WORDS and prev in {"last", "past", "this", "next"}:
                cues.add("period")
            if word in _RELATIVE_UNITS and (prev in _COUNT_ENDS or prev.isdecimal()):
                if after in {"ago", "earlier", "before", "prior"}:
                    cues.add("ago")
                # Longest prefix is "in one hundred and twenty one".
                if after in {"later", "after", "afterward", "afterwards"} or "in" in tokens[max(0, i - 6):i]:
                    cues.add("ahead")
    return cues


_ISO_DATE_EXACT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATE_TOKEN_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_SPEAKER_TAG_LINE_RE = re.compile(
    r"^\s*(?:(?:\*{1,2}|\[)\s*(?:user|human|assistant|agent|ai|system)\s*:?\s*(?:\*{1,2}|\])\s*:?|"
    r"(?:user|human|assistant|agent|ai|system)\s*[:\-])",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ResolvedTemporalAnchor:
    """A resolved inline temporal expression inside a conversational turn."""

    session_index: int
    turn_index: int
    speaker: str
    expression: str
    resolved_date: date
    days_to_query_date: int
    note: str
    snippet: str
    source_start: int = 0
    source_end: int = 0
    is_ambiguous: bool = False


def _parse_num_word(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdecimal():
        digits = raw.lstrip("0") or "0"
        return int(digits) if len(digits) <= 9 else None
    cleaned = raw.translate(_DATE_FOLD).lower()
    if cleaned in _COUNTS:
        return _COUNTS[cleaned]
    if cleaned.startswith("a couple"):
        return 2
    if not re.fullmatch(_NUMBER, cleaned):
        return None
    words = re.split(r"[-‐‑]|\s+", cleaned)
    if words[1] == "hundred":
        return 100 * _COUNTS[words[0]] + sum(_COUNTS[w] for w in words[2:] if w != "and")
    return sum(_COUNTS[w] for w in words)


def _shift_months(base: date, months_delta: int) -> date:
    total_m = (base.year * 12 + (base.month - 1)) + months_delta
    y, m0 = divmod(total_m, 12)
    m = m0 + 1
    max_d = calendar.monthrange(y, m)[1]
    return date(y, m, min(base.day, max_d))


def _relative_date(base: date, amount: int, unit: str = "day") -> date | None:
    """Ignore out-of-calendar expressions without losing other dates in the same text."""
    try:
        if unit.startswith(("day", "week")):
            return base + timedelta(days=amount * (7 if unit.startswith("week") else 1))
        return _shift_months(base, amount * (12 if unit.startswith("year") else 1))
    except (OverflowError, ValueError):
        return None


def _format_date_with_wd(d: date) -> str:
    return f"{d.isoformat()} ({_WEEKDAY_ABBR[d.weekday()]})"


def _snippet_around(text: str, start: int, end: int, radius: int = 75) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    s = " ".join(text[lo:hi].split())
    if lo > 0:
        s = "..." + s
    if hi < len(text):
        s = s + "..."
    return s


_TENSE_PAST_AUX = frozenset({"was", "were", "did", "had", "been"})
_TENSE_NONPAST = frozenset(
    {
        "will", "won't", "shall", "is", "are", "am", "can", "must", "should", "need", "needs",
        "plan", "plans", "going", "gonna", "due", "have", "has",
        # Futurate present: "my flight leaves on Saturday".
        "leaves", "starts", "begins", "opens", "closes", "arrives", "departs", "lands", "ends",
    }
)
_TENSE_PRESENT_BE = frozenset({"is", "are", "am"})
_TENSE_S_PRONOUNS = frozenset({"he", "she", "it", "that", "there", "what", "who", "here", "where", "let"})
_TENSE_ED_NON_VERBS = frozenset(
    {"need", "feed", "speed", "indeed", "hundred", "seed", "breed", "proceed", "succeed", "exceed", "shed"}
)


def _is_present_be(tok: str) -> bool:
    if tok in _TENSE_PRESENT_BE or tok.endswith(("'re", "'m")):
        return True
    return tok.endswith("'s") and tok[:-2] in _TENSE_S_PRONOUNS


def _clause_prefix(text: str, pos: int) -> str:
    start = max(text.rfind(c, 0, pos) for c in ".!?;:\n") + 1
    return text[start:pos].replace("’", "'")


def _clause_tense(text: str, pos: int) -> str | None:
    """Tense of the clause before ``pos``: ``"past"``, ``"nonpast"`` or ``None`` (no cue).

    Scans the last 12 words of the clause right to left; the nearest cue wins.
    """
    clause = _clause_prefix(text, pos).lower()
    toks = re.findall(r"[a-z]+(?:'[a-z]+)?", clause)[-12:]
    for i in range(len(toks) - 1, -1, -1):
        tok = toks[i]
        if tok in _TENSE_PAST_AUX:
            return "past"
        if tok == "due" and toks[i + 1 : i + 2] == ["to"]:
            continue  # "due to rain" is causal, not a schedule
        if tok in _TENSE_NONPAST or tok.endswith(("'ll", "'re", "'m")) or _is_present_be(tok):
            return "nonpast"
        if tok in _IRREGULAR_PAST_TO_BASE or tok in _CLAUSE_FINITE_PAST_VERBS or (
            len(tok) > 3 and tok.endswith("ed") and tok not in _TENSE_ED_NON_VERBS
        ):
            # A participle after a present be-form is passive present: "is scheduled".
            return "nonpast" if i > 0 and _is_present_be(toks[i - 1]) else "past"
    return None


_NEGATION = re.compile(r"\b(?:not|never|no longer|(?:did|was|were|have|has|had|wo)n['’]t(?!\s+forget\b))\b", re.I)
_POSSIBLE_NEGATION = re.compile(r"n(?:o|ever|['’]t)", re.I)
# New fields, bullets or paragraphs start a new claim. A wrapped line can
# continue the same sentence ("I didn't leave on\nMarch 5").
_JOIN = re.compile(r"[.!?;,]|\b(?:but|and)\b|\n(?=[ \t]*(?:\n|[-*•]\s|[a-z][\w -]{0,40}:))", re.I)


def _clause_breaks(text: str) -> list[tuple[int, int]]:
    """Scan once. Splitting the entire document per date makes long timelines quadratic."""
    if _POSSIBLE_NEGATION.search(text):
        return [(-1, 0), *(m.span() for m in _JOIN.finditer(text)), (len(text), len(text))]
    return []


def _in_negated_clause(text: str, breaks: list[tuple[int, int]], span: tuple[int, int]) -> bool:
    if not breaks:
        return False
    start, end = span
    # Match conjunctions on each side separately. Removing the date may create
    # word boundaries, especially between scripts that don't require spaces.
    prefix = text[breaks[bisect_left(breaks, (start, 0)) - 1][1] : start]
    suffix = text[end : breaks[bisect_left(breaks, (end, 0))][0]]
    return bool(_NEGATION.search(_JOIN.split(prefix)[-1] + " " + _JOIN.split(suffix, 1)[0]))


def resolve_inline_temporal_expressions(
    text: str,
    *,
    session_index: int,
    turn_index: int,
    speaker: str,
    anchor_date: date,
    query_date: date,
    _cues: set[str] | None = None,
) -> list[ResolvedTemporalAnchor]:
    """Resolve dates with source spans; ambiguous numeric candidates are not facts.

    For compatibility, month/day numeric candidates remain inspectable with
    ``is_ambiguous=True``. They must not be used as event dates or antecedents.
    """
    if not text:
        return []
    text = text[:12000]
    cues = _temporal_cues(text) if _cues is None else _cues
    if not cues:
        return []

    breaks = _clause_breaks(text)

    def matches(pattern: re.Pattern, cue: str):
        return pattern.finditer(text) if cue in cues else ()

    found: list[ResolvedTemporalAnchor] = []
    seen_keys: set[tuple[int, int, date]] = set()
    event_relative: list[tuple[re.Match[str], int, str]] = []

    def _add(
        match: re.Match[str], res_d: date | None, note: str, *, ambiguous: bool = False,
    ) -> ResolvedTemporalAnchor | None:
        span = match.span()
        if res_d is None or _in_negated_clause(text, breaks, span):
            return None
        key = (*span, res_d)
        if key in seen_keys:
            return None
        seen_keys.add(key)
        item = ResolvedTemporalAnchor(
            session_index=session_index, turn_index=turn_index, speaker=speaker, expression=match[0].strip(),
            resolved_date=res_d, days_to_query_date=(query_date - res_d).days,
            note="ambiguous numeric date; month/day candidate, not established" if ambiguous else note,
            snippet=_snippet_around(text, *span), source_start=span[0], source_end=span[1], is_ambiguous=ambiguous,
        )
        found.append(item)
        return item

    reference = _format_date_with_wd(anchor_date)

    def add_relative(match: re.Match, days: int) -> None:
        _add(match, _relative_date(anchor_date, days), f"relative to {reference}")

    for m in matches(_YESTERDAY_TOMORROW_RE, "near"):
        kw = m.group("kw").lower()
        days = 1 if kw in {"yesterday", "tomorrow"} else 2
        add_relative(m, -days if kw.endswith("yesterday") else days)

    if cues & {"foreign", "east"}:
        for m in _FOREIGN_DAY_RE.finditer(text):
            if (offset := _foreign_day_offset(m, text)) is not None:
                add_relative(m, offset)

    for m in matches(_DAY_DEICTIC_RE, "deictic"):
        add_relative(m, -1 if m.group("kw").lower().startswith("last") else 0)

    for m in matches(_REL_AGO_RE, "ago"):
        n = _parse_num_word(m.group("num"))
        if not n or n > 3650 or _partial_count(text, m.start()):
            continue
        unit = m.group("unit").lower()
        if m.group("dir").lower() != "ago":
            event_relative.append((m, -n, unit))
            continue
        d = _relative_date(anchor_date, -n, unit)
        _add(m, d, f"{n} {unit} before {reference}")

    for m in matches(_REL_AHEAD_RE, "ahead"):
        raw_n = m.group("in_num") or m.group("lat_num") or ""
        unit = (m.group("in_unit") or m.group("lat_unit") or "").lower()
        n = _parse_num_word(raw_n)
        if not n or n > 3650 or (m["lat_num"] and _partial_count(text, m.start())):
            continue
        if m.group("lat_num"):
            event_relative.append((m, n, unit))
            continue
        if _clause_tense(text, m.start()) == "past":
            continue  # "finished it in 3 days" is a duration, not a future date
        d = _relative_date(anchor_date, n, unit)
        _add(m, d, f"{n} {unit} after {reference}")

    for m in matches(_LAST_NEXT_WEEKDAY_RE, "weekday"):
        mod = " ".join(m.group("mod").lower().split())
        wd_name = m.group("wd")
        target_wd = _WEEKDAY_MAP.get(wd_name.lower())
        if target_wd is None:
            continue
        if mod in {"last", "this past"}:
            days_back = (anchor_date.weekday() - target_wd) % 7 or 7
            d = _relative_date(anchor_date, -days_back)
            _add(m, d, f"preceding {wd_name} before {reference}")
        elif mod == "this":
            # Bare "this <weekday>": the one in the current week, ahead unless the clause is past.
            if _clause_tense(text, m.start()) == "past":
                d = _relative_date(anchor_date, -((anchor_date.weekday() - target_wd) % 7))
            else:
                d = _relative_date(anchor_date, (target_wd - anchor_date.weekday()) % 7)
            _add(m, d, f"{wd_name} in week of {reference}")
        else:
            days_fwd = (target_wd - anchor_date.weekday()) % 7 or 7
            d = _relative_date(anchor_date, days_fwd)
            _add(m, d, f"upcoming {wd_name} after {reference}")

    for m in matches(_ON_WEEKDAY_RE, "weekday"):
        if speaker != "user":
            continue
        wd_name = m.group("wd")
        target_wd = _WEEKDAY_MAP.get(wd_name.lower())
        if target_wd is None:
            continue
        ctx_before = text[max(0, m.start() - 50) : m.start()].lower()
        tense = _clause_tense(text, m.start())
        if tense is None:
            # "On Thursday I have a haircut": the verb follows a clause-initial weekday.
            words = list(re.finditer(r"\S+", re.split(r"[.!?;:\n]", text[m.end() :], maxsplit=1)[0]))[:12]
            for i, word in enumerate(words):
                if tense := _clause_tense(text, m.end() + word.end()):
                    if word.group(0).lower() in {"have", "has"} and i + 1 < len(words):
                        # "On Thursday I have been sick / have finished it" is present perfect: past.
                        tense = _clause_tense(text, m.end() + words[i + 1].end())
                    break
        is_future = bool(_FUTURE_CUE_RE.search(ctx_before)) or tense == "nonpast"
        if is_future:
            days_fwd = (target_wd - anchor_date.weekday()) % 7
            d = _relative_date(anchor_date, days_fwd)
            _add(m, d, f"upcoming {wd_name} from {reference}")
        else:
            days_back = (anchor_date.weekday() - target_wd) % 7
            if days_back > 0:
                d = _relative_date(anchor_date, -days_back)
                _add(m, d, f"preceding {wd_name} in week of {reference}")

    month_first = list(matches(_MONTH_NAME_DATE_RE, "named"))
    # "5 October 12 people": a day-first match sharing its month with a month-first one keeps the old reading.
    day_first = [
        d for d in matches(_DAY_MONTH_DATE_RE, "named")
        if (i := bisect_right(month_first, d.start(), key=re.Match.end)) == len(month_first)
        or d.end() <= month_first[i].start()
    ]
    for m in (*month_first, *day_first, *matches(_CJK_MONTH_DAY_RE, "east")):
        if m.re is _CJK_MONTH_DAY_RE:
            mon_name = _MONTH_NAMES[int(m.group("cj_m")) - 1]
            day_num = int(m.group("cj_d"))
            yr_raw = None
        elif m.group("full_month"):
            mon_name = m.group("full_month")
            day_num = int(m.group("f_day"))
            yr_raw = m.group("f_year")
        else:
            # Abbreviated month requires a preposition, ordinal suffix, or explicit 4-digit year
            # so OCR chart axis ticks ("Jul 22 Aug 22 Sep 22") are never misparsed as day-of-month.
            if not (m.groupdict().get("ab_prep") or m.group("ab_ord") or m.group("ab_year")):
                continue
            mon_name = m.group("ab_month")
            day_num = int(m.group("ab_day"))
            yr_raw = m.group("ab_year")
        mon = _MONTH_MAP.get(mon_name.lower().rstrip("."))
        if mon is None or not (1 <= day_num <= 31):
            continue
        if yr_raw:
            yr = int(yr_raw)
        else:
            yr = anchor_date.year
            month_start = m.start("ab_month") if m.groupdict().get("ab_prep") else m.start()
            clause = _clause_prefix(text, month_start)
            try:
                try_curr = date(yr, mon, day_num)
                if _FUTURE_CUE_RE.search(clause) and not re.search(r"\b(?:was|were|had)\b", clause, re.IGNORECASE):
                    if try_curr < anchor_date:
                        yr += 1  # a stated future date already past this year is next year's
                elif (try_curr - anchor_date).days > 120:
                    yr -= 1
                elif (anchor_date - try_curr).days > 245 and _clause_tense(text, m.start()) != "past":
                    yr += 1  # "the trip is on January 5" said in December
            except ValueError:
                pass
        try:
            d = date(yr, mon, day_num)
        except ValueError:
            continue
        _add(m, d, "explicit calendar date")

    # Preserve "on 11/20/2026" as a single span, including the preposition.
    prefixed: set[int] = set()
    for m in matches(_ISO_OR_SLASH_DATE_RE, "numeric"):
        ambiguous = False
        if m.group("iso_y"):
            yr, mon, day_num = int(m.group("iso_y")), int(m.group("iso_m")), int(m.group("iso_d"))
        else:
            mon, day_num = int(m.group("sl_m")), int(m.group("sl_d"))
            ambiguous = mon != day_num and day_num <= 12
            raw_y = m.group("sl_y")
            yr = (int(raw_y) + (2000 if len(raw_y) == 2 else 0)) if raw_y else anchor_date.year
        try:
            d = date(yr, mon, day_num)
        except ValueError:
            continue
        if _add(m, d, "explicit date", ambiguous=ambiguous) and m["sl_pre"]:
            prefixed.add(m.start("sl_m"))

    for m in _NUMERIC_DATE_FORMS_RE.finditer(text) if cues & {"numeric", "east"} else ():
        if m.start() in prefixed or (parsed := _numeric_date(m[0])) is None:
            continue
        d, ambiguous = parsed
        _add(m, d, "explicit date", ambiguous=ambiguous)

    # Event-relative language is not deictic: "later" refers to a preceding
    # event, never implicitly to the session date. Limit antecedents to the
    # same or immediately previous sentence and require a single date.
    if event_relative and found:
        ends = [m.end() for m in re.finditer(r"[.!?]\s+", text)]
        sentences = {}
        for item in found:
            sentences.setdefault(bisect_right(ends, item.source_start), []).append(item)
        for m, amount, unit in sorted(event_relative, key=lambda item: item[0].start()):
            if m.group(0).lower().endswith("after") or re.match(r"\s+(?:to|than)\b", text[m.end() :], re.IGNORECASE):
                continue  # a named reference is not the preceding dated event
            if re.search(r"\bthat$", m.group(0), re.IGNORECASE) and not re.match(
                r"\s*(?:$|[,.;:!?])|\s+(?:I|you|he|she|it|we|they)\b",
                text[m.end() :],
                re.IGNORECASE,
            ):
                # Only a bare demonstrative may inherit the local date. A noun
                # phrase such as "that inspection" needs event-identity grounding,
                # which a nearby date alone cannot supply. Require a clause/end
                # boundary rather than enumerating possible event names.
                continue
            index = bisect_right(ends, m.start())
            for i in (index, index - 1):
                dates = {
                    None if a.is_ambiguous else a.resolved_date
                    for a in sentences.get(i, ()) if a.source_end <= m.start()
                }
                if dates:
                    break
            if len(dates) == 1 and (base := dates.pop()) is not None:
                d = _relative_date(base, amount, unit)
                if item := _add(m, d, f"event-relative to {_format_date_with_wd(base)}"):
                    sentences.setdefault(index, []).append(item)

    return sorted(found, key=lambda a: (a.source_start, a.source_end))


# Deictic periods. Separate from _LAST_WEEK_MONTH_RE, which the query side uses. "the last week"
# (a duration), "last week of the trip" and "my last week at Google" (a final one) are not the
# calendar period.
_PERIOD_INTERVAL_RE = re.compile(
    r"\b(?:earlier\s+this\s+(?P<earlier>week)|"
    + "".join(rf"(?<!\b{det} )" for det in ("the", "my", "your", "his", "her", "its", "our", "their"))
    + r"(?P<mod>last|this\s+past|this|next)\s+"
    r"(?P<unit>weekend|week|month|year))\b(?!\s+of\b)",
    re.IGNORECASE,
)
_FEW_AGO_RE = re.compile(r"\b(?:a\s+few|several)\s+(?P<unit>days?|weeks?)\s+ago\b", re.IGNORECASE)
_END_OF_MONTH_RE = re.compile(r"\bend\s+of\s+(?:the|this)\s+month\b", re.IGNORECASE)
_QUARTER_RE = re.compile(
    # Calendar quarters only: a fiscal "Q1 FY2025" may start in any month, so it gets no interval.
    r"\b(?:Q(?P<q>[1-4])|(?P<qw>first|second|third|fourth)\s+quarter)\s*(?:of\s+|,\s*)?"
    r"(?P<year>(?:19|20)\d{2})\b",
    re.IGNORECASE,
)
# Capitalised month names only: "we march on", "I may go" are not months. A following day number
# is a calendar date, which the day-anchor resolver already handles.
_IN_MONTH_RE = re.compile(
    r"\b(?:[Ii]n|[Dd]uring)\s+(?P<mon>January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\b(?:,?\s+(?:of\s+)?(?P<year>(?:19|20)\d{2})\b)?(?!\s*\d)"
)


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def resolve_inline_temporal_intervals(
    text: str, *, anchor_date: date, speaker: str, _cues: set[str] | None = None
) -> list[tuple[date, date, str, tuple[int, int]]]:
    """Resolve period expressions to inclusive ``(start, end, precision, span)`` day ranges.

    These are never day anchors: "last month" must not ground "on November 1".
    """
    if not text:
        return []
    text = text[:12000]
    cues = _temporal_cues(text) if _cues is None else _cues
    if _INTERVAL_CUES.isdisjoint(cues):
        return []

    breaks = _clause_breaks(text)

    def matches(pattern: re.Pattern, cue: str):
        return pattern.finditer(text) if cue in cues else ()

    found: list[tuple[date, date, str, tuple[int, int]]] = []

    def _add(start: date | None, end: date | None, precision: str, span: tuple[int, int]) -> None:
        if start is not None and end is not None and not _in_negated_clause(text, breaks, span):
            found.append((start, end, precision, span))

    week_start = anchor_date - timedelta(days=anchor_date.weekday())
    for m in matches(_PERIOD_INTERVAL_RE, "period"):
        if m.group("earlier"):
            _add(week_start, anchor_date, "week", m.span())
            continue
        mod = " ".join(m.group("mod").lower().split())
        step = -1 if mod in {"last", "this past"} else 1 if mod == "next" else 0
        unit = m.group("unit").lower()
        if unit in {"week", "weekend"}:
            if unit == "weekend" and step == 0 and anchor_date.weekday() < 5 and _clause_tense(text, m.start()) == "past":
                step = -1  # "I went hiking this weekend" said midweek
            offset = 7 * step
            start = offset + (5 if unit == "weekend" else 0)
            _add(_relative_date(week_start, start), _relative_date(week_start, offset + 6), unit, m.span())
        elif unit == "month":
            first = _relative_date(anchor_date.replace(day=1), step, "month")
            if first is not None:
                _add(first, _month_end(first.year, first.month), "month", m.span())
        else:
            year = anchor_date.year + step
            if 1 <= year <= 9999:
                _add(date(year, 1, 1), date(year, 12, 31), "year", m.span())

    for m in matches(_FEW_AGO_RE, "approx"):
        days = 7 if m.group("unit").lower().startswith("week") else 1
        _add(_relative_date(anchor_date, -6 * days), _relative_date(anchor_date, -2 * days), "approx", m.span())

    for m in matches(_END_OF_MONTH_RE, "end"):
        end = _month_end(anchor_date.year, anchor_date.month)
        _add(end - timedelta(days=6), end, "approx", m.span())

    for m in matches(_QUARTER_RE, "quarter"):
        q = int(m.group("q")) if m.group("q") else ("first", "second", "third", "fourth").index(m.group("qw").translate(_DATE_FOLD).lower()) + 1
        year = int(m.group("year"))
        _add(date(year, 3 * q - 2, 1), _month_end(year, 3 * q), "quarter", m.span())

    if speaker == "user":
        for m in matches(_IN_MONTH_RE, "in_month"):
            mon = _MONTH_MAP[m.group("mon").lower()]
            if m.group("year"):
                year = int(m.group("year"))
            else:
                clause = _clause_prefix(text, m.start())
                future = (
                    _FUTURE_CUE_RE.search(clause) and not re.search(r"\b(?:was|were|had)\b", clause, re.IGNORECASE)
                ) or _clause_tense(text, m.start()) == "nonpast"
                if future:
                    year = anchor_date.year + (mon < anchor_date.month)
                else:
                    year = anchor_date.year - (mon > anchor_date.month)
            if 1 <= year <= 9999:
                _add(date(year, mon, 1), _month_end(year, mon), "month", m.span())

    out: list[tuple[date, date, str, tuple[int, int]]] = []
    seen: set[tuple[date, date, str]] = set()
    for item in sorted(found, key=lambda f: f[3]):
        if item[:3] not in seen:
            seen.add(item[:3])
            out.append(item)
    return out


def valid_source_timezone(tz: Any) -> tzinfo | None:
    """Return a usable zone for an IANA name (or ``tzinfo``), else ``None``. Never raises."""
    if isinstance(tz, tzinfo):
        return tz
    if not isinstance(tz, str) or not tz.strip():
        return None
    try:
        return ZoneInfo(tz.strip())
    except Exception:
        return None


def coerce_local_date(
    created_at: datetime | date | str | None, tz: str | tzinfo | None = None
) -> date | None:
    """Coerce ``created_at`` to the writer's calendar ``date``.

    An aware instant is read in ``tz`` when that is a valid zone, otherwise in
    the machine's local zone (the rule ``query_time_window`` applies to an
    unspecified ``query_timezone``). Naive datetimes, dates and date-only
    strings are already wall-clock values and pass through unchanged.
    """
    if isinstance(created_at, str):
        raw = created_at.strip()
        if not raw:
            return None
        try:
            created_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                return None
    if isinstance(created_at, datetime):
        if created_at.tzinfo is None:
            return created_at.date()
        zone = valid_source_timezone(tz)
        try:
            if zone is not None:
                return created_at.astimezone(zone).date()
            return datetime.fromtimestamp(created_at.timestamp()).date()
        except (OverflowError, OSError, ValueError):
            return created_at.astimezone(UTC).date()
    if isinstance(created_at, date):
        return created_at
    return None


def _iso_day(raw: Any) -> date | None:
    if isinstance(raw, str) and _ISO_DATE_EXACT_RE.fullmatch(value := raw.strip()):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _anchor_dates(raw: Any) -> dict[date, None]:
    """Ordered set of validated calendar days."""
    if raw is None or not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return {}
    return {d: None for item in raw if (d := _iso_day(item)) is not None}


def normalize_temporal_anchors(raw: Any) -> list[str]:
    """Validate and deduplicate ISO ``YYYY-MM-DD`` anchor strings."""
    return [d.isoformat() for d in _anchor_dates(raw)]


#: How far a caller-supplied ``mentioned_at`` may run ahead of the clock it is checked against.
MENTIONED_AT_MAX_SKEW = timedelta(minutes=5)
_MENTIONED_AT_FLOOR = datetime(1900, 1, 1, tzinfo=UTC)


def parse_mentioned_at(value: Any, *, recorded_at: datetime | str | None = None) -> datetime:
    """When content was originally said or written, as aware UTC.

    ``created_at`` stays the recorded (transaction) time; this only dates the
    words. Raises ValueError unless ``value`` is an aware ISO 8601 string or
    datetime from 1900 up to ``recorded_at`` (now when omitted) plus clock skew,
    so a supplied time can date old history but never make a memory newer.
    """
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            value = None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("mentioned_at must be an ISO 8601 timestamp with timezone")
    if isinstance(recorded_at, str):
        try:
            recorded_at = datetime.fromisoformat(recorded_at.strip().replace("Z", "+00:00"))
        except ValueError:
            recorded_at = None
    if not isinstance(recorded_at, datetime):
        recorded_at = datetime.now(UTC)
    elif recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(tzinfo=UTC)
    try:
        value = value.astimezone(UTC)
        in_bounds = _MENTIONED_AT_FLOOR <= value <= recorded_at + MENTIONED_AT_MAX_SKEW
    except OverflowError:
        in_bounds = False
    if not in_bounds:
        raise ValueError("mentioned_at must be after 1900 and not later than when it is recorded")
    return value


def anchor_reference_time(created_at: Any, metadata: Any) -> Any:
    """The instant a source's relative words resolve against: its valid ``mentioned_at``, else ``created_at``."""
    raw = metadata.get("mentioned_at") if isinstance(metadata, Mapping) else None
    if raw is None:
        return created_at
    try:
        return parse_mentioned_at(raw, recorded_at=created_at)
    except (TypeError, ValueError):
        return created_at


def extract_iso_dates_from_text(raw: str) -> list[str]:
    """Extract unique validated ISO ``YYYY-MM-DD`` tokens from formatted anchor text."""
    if not raw or not isinstance(raw, str):
        return []
    return normalize_temporal_anchors(_ISO_DATE_TOKEN_RE.findall(raw))


def extract_write_time_temporal_anchors(
    content: str,
    *,
    created_at: datetime | date | str | None,
    actor: str = "user",
    tz: str | tzinfo | None = None,
) -> list[str]:
    """Extract deduplicated ordered ISO ``YYYY-MM-DD`` anchors relative to ``created_at``.

    Relative expressions ("yesterday", "last Friday") are resolved against the
    writer's calendar day: ``created_at`` read in ``tz`` (IANA name, normally the
    evidence's ``metadata["source_timezone"]``). When ``tz`` is missing or
    invalid the machine's local zone is used, the same default the query side
    applies to an unspecified ``query_timezone``; hosted and multi-user writers
    must therefore send ``source_timezone``.
    """
    return extract_write_time_dates(content, created_at=created_at, actor=actor, tz=tz, periods=False)[0]


_INTERVAL_PRECISIONS = frozenset({"week", "weekend", "month", "quarter", "year", "approx"})


def normalize_temporal_intervals(raw: Any) -> list[dict[str, str]]:
    """Validate and deduplicate ``{"start", "end", "precision"}`` inclusive ISO day ranges."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return []
    ranges = {}
    for item in raw:
        precision = item.get("precision") if isinstance(item, dict) else None
        if not isinstance(precision, str) or precision not in _INTERVAL_PRECISIONS:
            continue
        start, end = _iso_day(item.get("start")), _iso_day(item.get("end"))
        if start and end and start <= end:
            ranges[start, end, precision] = None
    return [{"start": start.isoformat(), "end": end.isoformat(), "precision": precision}
            for start, end, precision in ranges]


def extract_write_time_temporal_intervals(
    content: str,
    *,
    created_at: datetime | date | str | None,
    actor: str = "user",
    tz: str | tzinfo | None = None,
) -> list[dict[str, str]]:
    """Period expressions ("last month", "Q2 2025") as typed day ranges, on the anchors' calendar day."""
    return extract_write_time_dates(content, created_at=created_at, actor=actor, tz=tz, days=False)[1]


def extract_write_time_dates(
    content: str,
    *,
    created_at: datetime | date | str | None,
    actor: str = "user",
    tz: str | tzinfo | None = None,
    days: bool = True,
    periods: bool = True,
) -> tuple[list[str], list[dict[str, str]]]:
    """Share one cue scan and one writer-local reference day across both indexes."""
    if not content or not isinstance(content, str):
        return [], []
    content = content[:12000]
    cues = _temporal_cues(content)
    days = days and bool(cues - _INTERVAL_CUES)
    periods = periods and not _INTERVAL_CUES.isdisjoint(cues)
    if not days and not periods:
        return [], []
    reference = coerce_local_date(created_at, tz)
    if reference is None:
        return [], []
    speaker = (actor or "user").strip().lower() or "user"
    anchors, intervals = [], []
    if days:
        resolved = resolve_inline_temporal_expressions(
            content, session_index=0, turn_index=0, speaker=speaker,
            anchor_date=reference, query_date=reference, _cues=cues,
        )
        anchors = list(dict.fromkeys(a.resolved_date.isoformat() for a in resolved if not a.is_ambiguous))
    if periods:
        intervals = [
            {"start": start.isoformat(), "end": end.isoformat(), "precision": precision}
            for start, end, precision, _ in resolve_inline_temporal_intervals(
                content, anchor_date=reference, speaker=speaker, _cues=cues
            )
        ]
    return anchors, intervals


def format_temporal_anchor_index_text(anchors: Sequence[str]) -> str:
    """Format validated ISO dates for cross-backend BM25/FTS5/PG tsvector parity."""
    return " ".join(
        f"{d.isoformat()} {d.year:04d} {d.month:02d} {d.day:02d} {calendar.month_name[d.month]} {d.year:04d}"
        for d in _anchor_dates(anchors)
    )


def append_temporal_anchor_index_text(text: str, anchors: Sequence[str]) -> str:
    """Append formatted anchor tokens to ``text`` for lexical indexing without mutating callers."""
    anchor_text = format_temporal_anchor_index_text(anchors)
    if not anchor_text:
        return text
    if not text:
        return anchor_text
    if any(_SPEAKER_TAG_LINE_RE.match(line) is not None for line in text.splitlines()):
        return f"{text} {anchor_text}"
    return f"{text}\n{anchor_text}"


def lexical_index_text_for_hit(hit: Any) -> str:
    """Return lexical indexing text for ``hit`` (verbatim ``hit.text`` plus formatted anchors)."""
    text = getattr(hit, "text", "") or ""
    meta = getattr(hit, "metadata", None)
    anchors = meta.get("temporal_anchors") if isinstance(meta, dict) else None
    if anchors is None or (isinstance(anchors, (tuple, list)) and not anchors):
        return text
    return append_temporal_anchor_index_text(text, anchors)
