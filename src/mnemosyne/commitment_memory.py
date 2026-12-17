"""Source-backed commitments with explicit date precision and lifecycle.

Intentions remain data-only prospective records. A due/fired intention is never
evidence that its real-world task was completed. Cancellation and completion
require a later, matching user statement.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
import hashlib
import json
from itertools import islice
import os
import re
from typing import Any, Callable, NamedTuple
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mnemosyne._temporal_anchors import (
    _DATE_FOLD, _MONTH_MAP, _NUMERIC_DATE_TOKEN, _NUMBER, _parse_num_word,
    _WEEKDAY_NAMES as _WEEKDAYS, _WRITTEN_DAY, _WRITTEN_YEAR, _named_day, _numeric_date,
    anchor_reference_time,
)
from mnemosyne.models import Assertion, parse_dt
from mnemosyne.semantic_memory import SourceSpan, readable_prior_assertions, semantic_metadata, source_spans
from mnemosyne.text import NATIVE

_UNITS = ("minute", "hour", "day", "week", "month", "year")
_WEEKDAY = "(?:" + "|".join(_WEEKDAYS) + ")"
_EVENT_HINTS = NATIVE.DateHints([
    *_MONTH_MAP, *_WEEKDAYS, "at", "yesterday", "today", "tomorrow", *_UNITS, *(unit + "s" for unit in _UNITS)
]) if hasattr(NATIVE, "DateHints") else None
_DAY_WORD = (
    r"(?:the day after tomorrow|tomorrow|today|yesterday|in\s+(?P<amount>" + _NUMBER + r")\s+(?P<unit>"
    + "|".join(_UNITS) + r")s?|(?:(?:next|this|on|coming) )?(?P<weekday>" + _WEEKDAY + r")|"
    r"(?P<iso>\d{4}-\d{2}-\d{2})|(?P<numeric>" + _NUMERIC_DATE_TOKEN + ")|"
    + _WRITTEN_DAY + "(?:" + _WRITTEN_YEAR + ")?)"
)
# A clock alone needs minutes or a meridiem. A date permits "at 15", but not
# the first two digits of an address or the "15" in "at 15th Street".
_CLOCK = r"noon|midnight|\d{1,2}:\d{2}(?:\s*(?:am|pm))?|\d{1,2}\s*(?:am|pm)"
_TEMPORAL = re.compile(
    r"\b(?:(?:(?P<link>by|until|to|on|before)\s+)?" + _DAY_WORD + r"\b"
    r"(?:,?\s+at\s+(?P<clock>" + _CLOCK + r"|\d{1,2})\b(?!:\d))?"
    r"|at\s+(?P<standalone>" + _CLOCK + r")\b(?!:\d))", re.I,
)
_UNCERTAIN = re.compile(r"\b(?:if|maybe|perhaps|might|could|would|may|probably|think|guess|suppose|imagine"
                        r"|thinking|considering|hoping|wondering)\b", re.I)
_CONTRACTIONS = {"m": "am", "ll": "will", "ve": "have", "re": "are"}
# "I need to ..." / "We must ...": an obligation, never a past "-ed" verb. "must have left" is a past guess.
_OBLIGATION = re.compile(r"(?:I|We)\s+(?:(?:need|have|have got|got)\s+to|gotta|must|should|(?:am|are) supposed to)"
                         r"\s+(?!(?:have|been|be)\b)(.+)", re.I)
_UTC_ZONES = {"UTC", "Etc/UTC", "Etc/Universal", "Universal", "Etc/Zulu", "Zulu", "GMT", "Etc/GMT"}


def default_source_timezone() -> str | None:
    """The owner's IANA zone on this machine: MNEMOSYNE_TIMEZONE, else TZ, else /etc/localtime.

    Never a fixed offset (it would be wrong across DST), and None when unknown.
    """
    configured = os.environ.get("MNEMOSYNE_TIMEZONE")
    if configured:
        from mnemosyne.retrieval import resolve_query_timezone
        resolve_query_timezone(configured)  # an explicit but invalid zone fails loudly
        return configured
    tz = os.environ.get("TZ")
    name = tz.lstrip(":") if tz is not None else os.path.realpath("/etc/localtime").partition("zoneinfo/")[2]
    # shortcut: a UTC machine is assumed to be a server, not the user's zone; upgrade to a per-owner profile timezone setting
    if not name or name in _UTC_ZONES:
        return None
    try:
        ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return name


def _may_have_time(text):
    return _EVENT_HINTS is None or not text.isascii() or _EVENT_HINTS(text.lower())


def resolve_commitment_time(text: str, observed_at: datetime, timezone: str | None = None) -> dict:
    """Resolve one date/window. A choice of dates has no scheduled instant."""
    matches = list(islice(_TEMPORAL.finditer(text), 3)) if _may_have_time(text) else []
    return _event_time(matches, observed_at, timezone)


def _event_time(matches, observed_at, timezone):
    result = {"wording": "", "status": "unknown", "precision": "unknown",
              "timezone": timezone, "observed_at": observed_at.isoformat()}
    if not matches:
        return result
    match = matches[0]
    clock = match["clock"] or match["standalone"]
    result["wording"] = match[0]
    if len(matches) > 1:
        last = matches[-1]
        result["wording"] = match.string[match.start():last.end()]
        # A location may separate the clock from its date, as in "at noon in
        # the lobby tomorrow". Never join alternatives or separate sentences.
        if (len(matches) != 2 or match["clock"] or last["clock"]
                or bool(match["standalone"]) == bool(last["standalone"])
                or re.search(r"[.;?!\n]|\b(?:or|and|except|instead|rather|but)\b",
                             match.string[match.end():last.start()], re.I)):
            result.update(status="ambiguous", reason="multiple_event_dates")
            return result
        clock = match["standalone"] or last["standalone"]
        if match["standalone"]:
            match = last
    try:
        return _resolve_time(match, clock, observed_at, timezone, result)
    except OverflowError:
        result.update(status="ambiguous", reason="date_out_of_range")
        return result


def _resolve_time(match, clock, observed_at, timezone, result):
    try:
        zone = ZoneInfo(timezone) if timezone else None
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        result.update(status="ambiguous", reason="unknown_timezone")
        return result
    wording = match[0].translate(_DATE_FOLD).lower()
    day = None
    if explicit := match["iso"]:
        try:
            day = date.fromisoformat(explicit)
        except ValueError:
            result.update(status="ambiguous", reason="invalid_date")
            return result
    elif match_date := match["numeric"]:
        parsed = _numeric_date(match_date)
        if not parsed or parsed[1]:
            result.update(status="ambiguous", reason="ambiguous_numeric_date" if parsed else "invalid_date")
            return result
        day = parsed[0]
    elif match["md_name"] or match["dm_name"]:
        if not match["cal_year"]:
            result.update(status="ambiguous", reason="year_required")
            return result
        try:
            day = _named_day(match)
        except ValueError:
            result.update(status="ambiguous", reason="invalid_date")
            return result
    elif zone is None:
        result.update(status="ambiguous", reason="timezone_required")
        return result
    else:
        today = observed_at.astimezone(zone).date()
        if "day after tomorrow" in wording:
            day = today + timedelta(days=2)
        elif "tomorrow" in wording:
            day = today + timedelta(days=1)
        elif "today" in wording:
            day = today
        elif "yesterday" in wording:
            day = today - timedelta(days=1)
        elif match["standalone"]:
            day = today  # a clock time alone means its next occurrence, moved below if passed
        elif raw := match["amount"]:
            amount = _parse_num_word(raw)
            if amount is None:
                raise OverflowError
            if amount > 36525:
                result.update(status="ambiguous", reason="date_out_of_range")
                return result
            unit = match["unit"].translate(_DATE_FOLD).lower()
            if unit in {"minute", "hour"}:
                start = observed_at.astimezone(UTC) + timedelta(seconds=amount * (60 if unit == "minute" else 3600))
                result.update(status="resolved", precision="instant", date=start.astimezone(zone).date().isoformat(),
                              start=start.isoformat(), end=start.isoformat())
                return result
            try:
                if unit in {"month", "year"}:
                    months = today.year * 12 + today.month - 1 + amount * (12 if unit == "year" else 1)
                    year, month0 = divmod(months, 12)
                    # Month/year arithmetic preserves calendar meaning. An
                    # impossible date is surfaced rather than silently moved.
                    day = date(year, month0 + 1, today.day)
                else:
                    day = today + timedelta(days=amount * (7 if unit == "week" else 1))
            except (ValueError, OverflowError):
                result.update(status="ambiguous", reason="invalid_relative_date")
                return result
        elif weekday := match["weekday"]:
            weekday = _WEEKDAYS.index(weekday.translate(_DATE_FOLD).lower())
            next_day = today + timedelta(days=(weekday - today.weekday()) % 7)
            if next_day == today and not re.search(r"\bthis\b", wording):
                next_day += timedelta(days=7)
            # "Next Friday" can mean this coming Friday or the following
            # week. Bare weekdays also lack an explicit week reference.
            if re.search(r"\b(?:this|coming)\b", wording):
                day = next_day
            else:
                result.update(status="ambiguous", precision="day", reason="weekday_reference_ambiguous",
                              candidate_dates=[next_day.isoformat(), (next_day + timedelta(days=7)).isoformat()])
                return result
    if day is None:
        return result
    result.update(date=day.isoformat(), precision="day")
    if zone is None:
        result.update(status="ambiguous", reason="timezone_required")
        return result
    start = datetime.combine(day, time.min, zone)
    if clock:
        clock = clock.translate(_DATE_FOLD).lower()
        clock = {"noon": "12pm", "midnight": "12am"}.get(clock, clock)
        clock = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", clock)
        hour, minute = int(clock[1]), int(clock[2] or 0)
        if minute > 59 or hour > (12 if clock[3] else 23) or clock[3] and hour == 0:
            result.update(status="ambiguous", reason="invalid_time")
            return result
        if not clock[3] and clock[2] is None and hour <= 12:
            result.update(status="ambiguous", reason="meridiem_required")
            return result
        if clock[3]:
            hour = hour % 12 + (12 if clock[3] == "pm" else 0)
        start = datetime.combine(day, time(hour, minute), zone)
        if match["standalone"] and start < observed_at:
            day += timedelta(days=1)
            start = datetime.combine(day, time(hour, minute), zone)
            result["date"] = day.isoformat()
        if start.replace(fold=0).utcoffset() != start.replace(fold=1).utcoffset() or start.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != start.replace(tzinfo=None):
            result.update(status="ambiguous", reason="daylight_saving_transition")
            return result
        end = start
        result["precision"] = "instant"
    else:
        end = datetime.combine(day + timedelta(days=1), time.min, zone)
    result.update(status="resolved", start=start.astimezone(UTC).isoformat(), end=end.astimezone(UTC).isoformat())
    return result


_PAST_VERBS = {
    "met": "meet", "paid": "pay", "sent": "send", "wrote": "write", "written": "write",
    "bought": "buy", "brought": "bring", "made": "make", "done": "do", "did": "do",
    "read": "read", "ran": "run", "built": "build", "took": "take", "taken": "take",
    "went": "go", "gone": "go", "gave": "give", "given": "give", "spoke": "speak",
    "spoken": "speak", "chose": "choose", "chosen": "choose", "found": "find",
    "flew": "fly", "flown": "fly", "drove": "drive", "driven": "drive", "held": "hold",
    "left": "leave", "kept": "keep", "set": "set", "put": "put", "got": "get",
    "gotten": "get", "sold": "sell", "taught": "teach", "told": "tell",
}


def _action_verb(word: str) -> str:
    """Inflection-normalize a verb, leaving the action's objects untouched."""
    word = _PAST_VERBS.get(word, word)
    if word.endswith("ied"):
        return word[:-3] + "y"
    suffix = 3 if word.endswith("ing") else 2 if word.endswith("ed") else 0
    if suffix and len(word) > suffix + 2:
        word = word[:-suffix]
        if len(word) > 2 and word[-1] == word[-2] and word[-1] not in "lsz":
            word = word[:-1]
    # The base and its -ed/-ing variants share a stem even for silent-e verbs.
    return word[:-1] if word.endswith("e") and not word.endswith("ee") else word


def _action_key(action: str) -> str:
    text = action.casefold()
    text = re.sub(r"\b(?:my|our|the|a|an|with|to)\b", " ", text)
    words = re.findall(r"[\w-]+", text)
    if len(words) > 1 and words[0] in {"finish", "complete"}:
        del words[0]  # "I finished X" is parsed as bare "X"
    if words:
        words[0] = _action_verb(words[0])
    return " ".join(words)


_ACTION_START = re.compile(r"(?:I|We|meet|call|visit|pay|submit|finish|launch)\b", re.I)
_REMINDER = re.compile("remind me", re.I)
_COMPLETION = re.compile(r"(?:I|We)\s+(?:(?:have|had)\s+)?(?:already\s+|just\s+)?(" + "|".join(_PAST_VERBS) + r"|(?!(?:need|feed|proceed|exceed|succeed)\b)[a-z]+ed)\s+(.+)", re.I)
_REMIND_DATE = re.compile(r"Remind me\s+(?P<due>" + _TEMPORAL.pattern + r")\s*,?\s+to\s+(?P<task>.+)", re.I)
_DATE_REMIND = re.compile(r"(?P<due>" + _TEMPORAL.pattern + r")\s*,?\s*remind me to\s+(?P<task>.+)", re.I)


def commitment_changes(source, clauses: list[str] | dict[str, SourceSpan], timezone: str | None = None) -> list[dict]:
    changes = []
    said_at = anchor_reference_time(source.created_at, source.metadata)
    for span in source_spans(source, clauses):
        text = span.quote.strip().rstrip(".! ")
        if not (_ACTION_START.match(text) or _REMINDER.search(text)):
            continue
        text = re.sub(r"\b(I|We)['’](m|ll|ve|re)\b", lambda m: m[1] + " " + _CONTRACTIONS[m[2].lower()], text, flags=re.I)
        # "I promised Maria I would X" is a promise to X, not a hedge on "would".
        text = re.sub(r"^(I|We) promised [A-Z][\w-]*(?: that)? (?:(?:I|we) (?:would|will)|(?:I|we)['’]d) ", r"\1 promised to ", text)
        kind, action, needs_time = "pending", None, False
        if m := _OBLIGATION.fullmatch(text):
            action, needs_time = m[1], True
        elif m := re.fullmatch(r"(?:I|We)\s+(?:cancel(?:led|ed)?|called off|no longer plan to)\s+(.+)", text, re.I):
            kind, action = "cancelled", m[1]
        elif m := re.fullmatch(r"(?:I|We)\s+(?:(?:have|had)\s+)?(?:already\s+|just\s+)?(?:completed|finished)\s+(.+)", text, re.I):
            kind, action = "completed", m[1]
        elif m := _COMPLETION.fullmatch(text):
            # Rescheduling/cancellation is handled as a transition below.
            if (m[1].lower() in {"rescheduled", "postponed", "moved", "cancelled", "canceled", "decided", "promised", "committed"}
                    or m[1].lower() in {"read", "set", "put"} and not re.search(r"\b(?:have|had|already|just|yesterday)\b", text, re.I)
                    or m[1].lower() == "got" and re.match(r"(?:I|We)\s+have\s+got\b", text, re.I)):  # possession
                m = None
            else:
                kind, action = "completed", m[1] + " " + m[2]
        if action is not None:
            pass
        elif m := re.fullmatch(r"(?:I|We)\s+(?:(?:decided to|will)\s+)?(?:reschedul(?:e|ed)|postpon(?:e|ed)|mov(?:e|ed))\s+(.+)", text, re.I):
            # Moving an asset to a host is a relocation, not a calendar edit.
            # "move" denotes rescheduling only for an explicit scheduled event.
            if re.search(r"\bmov(?:e|ed)\b", m[0], re.I) and not re.search(
                r"\b(?:meeting|appointment|call|deadline|booking|session|interview|visit|presentation|reservation|schedule)\b", m[1], re.I,
            ):
                continue
            kind, action = "rescheduled", m[1]
        elif m := re.fullmatch(r"(?:I|We)\s+(?:(?:plan|intend|committed|commit|promised|promise|decided)\s+to|will|am going to|are going to)\s+(.+)", text, re.I):
            action = m[1]
        elif m := re.fullmatch(r"(?:Remind me to)\s+(.+)", text, re.I):
            action = m[1]
        elif m := _REMIND_DATE.fullmatch(text) or _DATE_REMIND.fullmatch(text):
            action = m["task"] + " " + m["due"]  # the date is resolved and stripped from the action below
        elif (m := re.fullmatch(r"(?:(?:I|We)\s+)?((?:meet|call|visit|pay|submit|finish|launch)\s+.+)", text, re.I)
              or re.fullmatch(r"(?:I|We)\s+have\s+(?:got\s+)?(?:an?\s+)?((?:[\w-]+\s+)?(?:meeting|call|appointment|interview|exam"
                              r"|flight|class|session|deadline|reservation|presentation)\b.+)", text, re.I)
              or re.fullmatch(r"(?:I|We)\s+(?:am|are)\s+((?!(?:feeling|being|having|getting)\b)[a-z]+ing\s+.+)", text, re.I)):
            action, needs_time = m[1], True
        if action is None:
            continue
        matches = []
        # append returns None, so sub keeps the original match for resolution
        # and removes its words (including the month "May") in one pass.
        if _may_have_time(action):
            action = _TEMPORAL.sub(matches.append, action)
        if (needs_time and not matches) or _UNCERTAIN.search(action):
            continue
        previous_temporal = None
        if kind == "rescheduled" and len(matches) > 1:
            # Split on the destination marker, so a clock stays with its date.
            for i, match in enumerate(matches[1:], 1):
                if (match["link"] or "").lower() in {"to", "until"}:
                    previous_temporal = _event_time(matches[:i], said_at, timezone)
                    matches = matches[i:]
                    break
        temporal = _event_time(matches, said_at, timezone)
        if kind == "pending" and temporal["status"] == "resolved" and parse_dt(temporal["end"]) < source.created_at:
            continue  # "I have to say it went well yesterday" is not a reminder
        action = re.sub(r"\s+from$", "", action.strip(" ,.;")).strip()
        # A statement of an undated decision is retained by the semantic fact
        # path. It becomes prospective memory only for an explicit future act.
        if kind == "pending" and not temporal["wording"] and re.match(r"(?:I|We) decided to\b", text, re.I):
            continue
        if not action or len(action) > 500:
            continue
        changes.append({"state": kind, "action": action, "action_key": _action_key(action), "span": span,
                        "event_time": temporal, "previous_event_time": previous_temporal})
    return changes


def commitment_display_status(intention, *, now: datetime) -> str:
    """Distinguish a reminder firing/overdue date from actual task completion."""
    state = intention.action.get("commitment_state")
    if state in {"completed", "cancelled", "rescheduled"}:
        return state
    if intention.status == "cancelled":
        return "cancelled"
    temporal = intention.action.get("event_time", {})
    end = parse_dt(temporal.get("end")) or intention.due_at
    return "overdue" if now >= end else "pending"


class _CommitmentPreview(NamedTuple):
    """Consult real history but materialize only the chosen plan in the scratch engine."""
    reader: Any
    rows: list[dict]
    include: Callable[[dict], None]


def _reminder_id(identifier: str) -> str:
    return str(uuid5(NAMESPACE_URL, "commitment-intention-v1:" + identifier))


def _commitment_targets(engine, source, rows, change, said_at):
    """Match the original appointment, never a reschedule's destination."""
    selector = change["previous_event_time"] if change["state"] == "rescheduled" else change["event_time"]
    # A completion can happen before or after the appointment. Its date
    # only breaks ties. An explicit cancellation or "from" date is binding.
    def matches(when):
        if not selector or not selector.get("wording"):
            return True
        if selector.get("status") != "resolved" and selector.get("reason") != "timezone_required":
            return False
        if selector.get("precision") == when.get("precision") == "instant":
            return selector.get("start") == when.get("start")
        return bool(selector.get("date")) and selector["date"] == when.get("date")

    completed = change["state"] == "completed"
    candidates = []
    for row in rows:
        if row["status"] != "active":
            continue
        state = row.get("calibration", {})
        if state.get("commitment_state") != "pending" or not (completed or matches(state.get("event_time", {}))):
            continue
        if _action_key(state.get("action", "")) != change["action_key"]:
            continue
        if (parse_dt(row.get("valid_from")) or said_at) <= said_at:
            candidates.append(row)
    targets = readable_prior_assertions(engine, source, candidates)
    if completed and len(targets) > 1:
        targets = [r for r in targets if matches(r["calibration"].get("event_time", {}))]
    return targets


def project_commitment_memory(engine, source, policy: dict, clauses: list[str], *, timezone=None, agent_id="codex", session_id=None) -> dict:
    """Project state through ordinary assertion/intention writers, idempotently.

    A reschedule creates an immutable, newly sourced intention and cancels its
    predecessor. This preserves custody without mutating an old intention's
    source set or treating a reminder's fired status as real task completion.
    """
    timezone = source.metadata.get("timezone") or source.metadata.get("time_zone") or timezone
    changes = commitment_changes(source, clauses, timezone) if source.branch == "main" else []
    return _apply_commitment_changes(engine, source, policy, changes, agent_id, session_id)


def _apply_commitment_changes(engine, source, policy, changes, agent_id, session_id, *,
                              preview: _CommitmentPreview | None = None) -> dict:
    from mnemosyne._engine_prospective import find_intention
    from mnemosyne.engine import Intention, intention_revision
    report = {"assertion_ids": [], "intention_ids": [], "created_count": 0, "unresolved": []}
    if source.branch != "main" or not changes:
        # Prospective storage currently has no branch column. Do not leak
        # speculative branch commitments into the live main schedule.
        return report
    # An imported older statement can neither change nor date a commitment made after it was said.
    said_at = anchor_reference_time(source.created_at, source.metadata)

    def cancel_predecessor(previous, identifier):
        if previous is None:
            return
        old_id = previous.get("calibration", {}).get("intention_id")
        if not old_id or old_id != _reminder_id(previous["id"]):
            return
        old = find_intention(engine, source.tenant_id, old_id)
        if old is not None and old.user_id == source.user_id and old.status == "scheduled":
            engine.cancel_intention(source.tenant_id, old.intention_id, cancelled_by=source.user_id,
                                    session_id=old.session_id or session_id or "memory-projection",
                                    expected_revision=intention_revision(old),
                                    idempotency_key="commitment:" + identifier)

    # A new plan needs only its own creation record for retries. Changes
    # may refer to other plans, including ones created earlier in this turn.
    from mnemosyne.memory_formation import _scoped_rows
    identifiers = []
    for change in changes:
        original = change.get("identity_span", change["span"])
        key = ["commitment-state-v1", source.tenant_id, source.user_id, source.cid, original.start, change["state"]]
        identifiers.append(str(uuid5(NAMESPACE_URL, json.dumps(key))))
    if preview:
        reader, rows = preview.reader, preview.rows
    else:
        reader = engine
        lookup = ({"ids": identifiers} if all(c["state"] == "pending" for c in changes)
                  else {"user_id": source.user_id, "_predicate": "commitment_state"})
        rows = _scoped_rows(engine, source.tenant_id, "main", **lookup)

    def owned(row):
        return (row.get("tenant_id", source.tenant_id) == source.tenant_id and row.get("user_id") == source.user_id
                and row.get("branch", "main") == "main" and row["predicate"] == "commitment_state")

    by_id = {r["id"]: r for r in rows if owned(r)}
    for index, (change, identifier) in enumerate(zip(changes, identifiers, strict=True)):
        span = change["span"]
        original = change.get("identity_span", span)
        prior = by_id.get(identifier)
        if prior is not None:
            previous = by_id.get(prior.get("calibration", {}).get("previous_assertion_id"))
            # A retry completes an interrupted state-write/cancel sequence.
            if (previous and previous.get("scope", {}).get("commitment_id") == prior.get("scope", {}).get("commitment_id")
                    and readable_prior_assertions(reader, source, [previous])):
                cancel_predecessor(previous, identifier)
            report["assertion_ids"].append(identifier)
            if prior.get("calibration", {}).get("intention_id"):
                report["intention_ids"].append(prior["calibration"]["intention_id"])
            continue
        if change["state"] == "rescheduled" and change["event_time"].get("reason") == "multiple_event_dates":
            report["unresolved"].append({"source_span": span.to_dict(), "reason": "multiple_event_dates",
                                         "action": change["action"]})
            continue
        is_change = change["state"] != "pending"
        candidates = _commitment_targets(reader, source, by_id.values(), change, said_at) if is_change else []
        if is_change and not candidates and change["state"] == "completed":
            continue  # An ordinary past-tense fact does not invent a prior commitment.
        if is_change and len(candidates) != 1:
            report["unresolved"].append({"source_span": span.to_dict(), "reason": "ambiguous_commitment_target" if candidates else "missing_commitment_target", "action": change["action"]})
            continue
        previous = candidates[0] if is_change else None
        if previous:
            link = previous["calibration"].get("intention_id")
            if link and link != _reminder_id(previous["id"]):
                report["unresolved"].append({"source_span": span.to_dict(), "reason": "invalid_commitment_link",
                                             "action": change["action"]})
                continue
            if preview and previous.get("source_evidence_cids") != [source.cid]:
                preview.include(previous)
        commitment_id = previous["scope"]["commitment_id"] if previous else hashlib.sha256(identifier.encode()).hexdigest()[:24]
        state = "pending" if change["state"] == "rescheduled" else change["state"]
        temporal = change["event_time"]
        intention_id = None
        if state == "pending" and temporal["status"] == "resolved":
            intention_id = _reminder_id(identifier)
            start = parse_dt(temporal["start"])
            trigger = {"at": temporal["start"]} if temporal["precision"] == "instant" else {"start": temporal["start"], "end": temporal["end"]}
            existing = find_intention(engine, source.tenant_id, intention_id)
            # Replay an interrupted legacy write with its exact creation digest. A new assertion
            # still cites the eligible occurrence, even if a previous writer cited a quotation.
            citation = original if existing and existing.action.get("source_spans") == [original.to_dict()] else span
            intention = Intention(
                intention_id=intention_id, tenant_id=source.tenant_id, user_id=source.user_id,
                # A re-projection keeps the first writer's agent, so the idempotent retry digest still matches.
                agent_id=existing.agent_id if existing else agent_id, session_id=None,
                trigger_type="exact_time" if temporal["precision"] == "instant" else "time_window",
                trigger_expression=trigger, due_at=start, evidence_ids=[source.cid],
                action={"type": "memory_commitment", "text": change["action"], "commitment_id": commitment_id,
                        "commitment_state": "pending", "action_key": change["action_key"],
                        "event_time": temporal, "source_spans": [citation.to_dict()],
                        "derivation_version": "semantic-memory-v1", "notifications": False},
            )
            engine.schedule_intention(intention, idempotent=True)
            report["created_count"] += int(existing is None)
            report["intention_ids"].append(intention_id)
        elif state == "pending":
            report["unresolved"].append({"source_span": span.to_dict(), "reason": temporal.get("reason", "date_unspecified"), "action": change["action"]})
        metadata = semantic_metadata(source, span, commitment_id=commitment_id, commitment_state=state,
                                     transition=change["state"], action=change["action"], action_key=change["action_key"],
                                     event_time=temporal, intention_id=intention_id,
                                     previous_assertion_id=previous["id"] if previous else None)
        date_text = temporal.get("date") or temporal.get("wording")
        obj = f"{state}: {change['action']}" + (f" ({date_text})" if date_text else "")
        fact = Assertion(tenant_id=source.tenant_id, user_id=source.user_id, branch="main",
                         subject="user", predicate="commitment_state", object=obj,
                         scope={"commitment_id": commitment_id}, calibration=metadata,
                         valid_from=said_at, source_evidence_cids=[source.cid],
                         status="active", trust_tier=source.trust_tier, access_policy=dict(policy), id=identifier)
        engine.upsert_assertion(fact)
        if index + 1 < len(changes):
            touched = [identifier] + [rid for rid, row in by_id.items() if row.get("scope", {}).get("commitment_id") == commitment_id]
            by_id.update((r["id"], r) for r in _scoped_rows(engine, source.tenant_id, "main", ids=touched)
                         if r["id"] in touched and owned(r))
        report["created_count"] += 1
        report["assertion_ids"].append(identifier)
        cancel_predecessor(previous, identifier)
    return report
