"""Source-backed commitments with explicit date precision and lifecycle.

Intentions remain data-only prospective records. A due/fired intention is never
evidence that its real-world task was completed. Cancellation and completion
require a later, matching user statement.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
import calendar
import hashlib
import json
import os
import re
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mnemosyne._temporal_anchors import anchor_reference_time
from mnemosyne.models import Assertion, parse_dt
from mnemosyne.semantic_memory import SourceSpan, semantic_metadata, source_spans

_WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
_NUMBER_WORDS = {word: index for index, word in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_NUMBER_WORDS.update({"a": 1, "an": 1, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90})
_NUMBER = r"(?:\d+|(?:" + "|".join(_NUMBER_WORDS) + r")(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?)"
_MONTH = r"(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
_DAY_WORD = (r"(?:the day after tomorrow|tomorrow|today|yesterday|in " + _NUMBER + r" (?:minutes?|hours?|days?|weeks?|months?|years?)|"
             r"(?:next|this|on|coming) (?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)|"
             r"Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|\d{4}-\d{2}-\d{2}|"
             + _MONTH + r"\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?|\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTH + r"(?:\s+\d{4})?)")
_TEMPORAL = re.compile(r"(?:\b(?:by|until|to|on|before)\s+)?\b" + _DAY_WORD + r"\b(?:\s+at\s+(?:noon|midnight|\d{1,2}(?::\d{2})?\s*(?:am|pm)?))?"
                       # A clock time alone ("at 5pm") needs a meridiem or minutes to be a time at all.
                       r"|\bat\s+(?:noon|midnight|\d{1,2}:\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm))\b", re.I)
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


def resolve_commitment_time(text: str, observed_at: datetime, timezone: str | None = None) -> dict:
    """Resolve a date/window, preserving uncertainty instead of inventing time."""
    match = _TEMPORAL.search(text)
    result = {"wording": match[0] if match else "", "status": "unknown",
              "precision": "unknown", "timezone": timezone, "observed_at": observed_at.isoformat()}
    if match is None:
        return result
    try:
        zone = ZoneInfo(timezone) if timezone else None
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        result.update(status="ambiguous", reason="unknown_timezone")
        return result
    wording = match[0].lower()
    explicit = re.search(r"\d{4}-\d{2}-\d{2}", wording)
    named = re.search(r"(" + _MONTH + r")\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", wording, re.I)
    reverse_named = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+(" + _MONTH + r")(?:\s+(\d{4}))?", wording, re.I)
    day = None
    if explicit:
        try:
            day = date.fromisoformat(explicit[0])
        except ValueError:
            result.update(status="ambiguous", reason="invalid_date")
            return result
    elif named or reverse_named:
        month_text, day_text, year_text = named.groups() if named else (reverse_named[2], reverse_named[1], reverse_named[3])
        if year_text is None:
            result.update(status="ambiguous", reason="year_required")
            return result
        month = next(i for i in range(1, 13) if calendar.month_name[i].lower().startswith(month_text[:3].lower()))
        try:
            day = date(int(year_text), month, int(day_text))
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
        elif wording.startswith("at "):
            day = today  # a clock time alone means its next occurrence, moved below if passed
        elif offset := re.search(r"in (" + _NUMBER + r") (minute|hour|day|week|month|year)s?", wording):
            amount = int(offset[1]) if offset[1].isdigit() else sum(_NUMBER_WORDS[word] for word in re.split(r"[- ]", offset[1]))
            if amount > 36525:
                result.update(status="ambiguous", reason="date_out_of_range")
                return result
            unit = offset[2]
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
        else:
            weekday = next((i for i, name in enumerate(_WEEKDAYS) if name in wording), None)
            if weekday is not None:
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
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    clock_word = re.search(r"\bat\s+(noon|midnight)\b", wording)
    if clock_word:
        wording = wording[:clock_word.start()] + ("at 12:00pm" if clock_word[1] == "noon" else "at 12:00am")
    clock = re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", wording)
    if clock:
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
        if wording.startswith("at ") and start < observed_at:
            day += timedelta(days=1)
            start = datetime.combine(day, time(hour, minute), zone)
            result["date"] = day.isoformat()
        if start.replace(fold=0).utcoffset() != start.replace(fold=1).utcoffset() or start.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != start.replace(tzinfo=None):
            result.update(status="ambiguous", reason="daylight_saving_transition")
            return result
        end = start
        result["precision"] = "instant"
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
_REMIND_DATE = re.compile(r"Remind me\s+(" + _TEMPORAL.pattern + r")\s*,?\s+to\s+(.+)", re.I)
_DATE_REMIND = re.compile(r"(" + _TEMPORAL.pattern + r")\s*,?\s*remind me to\s+(.+)", re.I)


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
        kind, action = "pending", None
        if m := _OBLIGATION.fullmatch(text):
            if not _TEMPORAL.search(m[1]):
                continue  # an undated need ("I need to stop eating sugar") is not a reminder
            action = m[1]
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
            action = m[2] + " " + m[1]  # the date is resolved and stripped from the action below
        elif m := re.fullmatch(r"(?:(?:I|We)\s+)?((?:meet|call|visit|pay|submit|finish|launch)\s+.+)", text, re.I):
            if _TEMPORAL.search(m[1]):
                action = m[1]
        elif m := re.fullmatch(r"(?:I|We)\s+have\s+(?:got\s+)?(?:an?\s+)?((?:[\w-]+\s+)?(?:meeting|call|appointment|interview|exam"
                               r"|flight|class|session|deadline|reservation|presentation)\b.+)", text, re.I):
            if _TEMPORAL.search(m[1]):
                action = m[1]
        elif m := re.fullmatch(r"(?:I|We)\s+(?:am|are)\s+((?!(?:feeling|being|having|getting)\b)[a-z]+ing\s+.+)", text, re.I):
            if _TEMPORAL.search(m[1]):  # "I'm meeting Sam on <date>" is a plan
                action = m[1]
        # Only check uncertainty for a possible action. A date can include the month "May".
        if action is None or _UNCERTAIN.search(_TEMPORAL.sub("", text)):
            continue
        temporal_matches = list(_TEMPORAL.finditer(action))
        temporal_text = action
        dated = [m for m in temporal_matches if not m[0].lower().startswith("at ")]
        if dated and len(dated) < len(temporal_matches):
            # A lone clock ("at 3pm tomorrow") is the time of the date beside it, not a second date.
            clocks = [m[0] for m in temporal_matches if m[0].lower().startswith("at ")]
            if len(dated) == 1 and len(clocks) == 1 and " at " not in dated[0][0].lower():
                temporal_text, temporal_matches = f"{dated[0][0]} {clocks[0]}", dated
            elif kind == "rescheduled":
                temporal_matches = dated
        previous_temporal = None
        if kind == "rescheduled" and len(temporal_matches) > 1:
            # "from tomorrow to Friday" describes two dates; never schedule
            # the replacement on the old date simply because it came first.
            previous_temporal = resolve_commitment_time(temporal_matches[0][0], said_at, timezone)
            temporal_text = temporal_matches[-1][0]
        temporal = resolve_commitment_time(temporal_text, said_at, timezone)
        if kind != "rescheduled" and len(temporal_matches) > 1:
            temporal.update(status="ambiguous", reason="multiple_event_dates")
        if kind == "pending" and temporal["status"] == "resolved" and parse_dt(temporal["end"]) < source.created_at:
            continue  # "I have to say it went well yesterday" is not a reminder
        action = _TEMPORAL.sub("", action).strip(" ,.;")
        action = re.sub(r"\s+from\s*$", "", action).strip()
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


def _commitment_readable(engine, source, row) -> bool:
    from mnemosyne.retrieval import projection_sources_readable
    return bool(row.get("source_evidence_cids")) and projection_sources_readable(
        engine, row["source_evidence_cids"], tenant_id=source.tenant_id, branch=source.branch,
        filt={"tenant_id": source.tenant_id, "user_id": source.user_id, "principal": source.user_id},
        policy=engine.policy,
    )


def project_commitment_memory(engine, source, policy: dict, clauses: list[str], *, timezone=None, agent_id="codex", session_id=None) -> dict:
    """Project state through ordinary assertion/intention writers, idempotently.

    A reschedule creates an immutable, newly sourced intention and cancels its
    predecessor. This preserves custody without mutating an old intention's
    source set or treating a reminder's fired status as real task completion.
    """
    timezone = source.metadata.get("timezone") or source.metadata.get("time_zone") or timezone
    changes = commitment_changes(source, clauses, timezone) if source.branch == "main" else []
    return _apply_commitment_changes(engine, source, policy, changes, agent_id, session_id)


def _apply_commitment_changes(engine, source, policy, changes, agent_id, session_id) -> dict:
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
        old = find_intention(engine, source.tenant_id, old_id)
        if old is not None and old.status == "scheduled":
            engine.cancel_intention(source.tenant_id, old.intention_id, cancelled_by=source.user_id,
                                    session_id=old.session_id or session_id or "memory-projection",
                                    expected_revision=intention_revision(old),
                                    idempotency_key="commitment:" + identifier)

    # One scan per capture; each write refreshes only the rows it can touch (same commitment scope).
    from mnemosyne.memory_formation import _scoped_rows
    by_id = {r["id"]: r for r in _scoped_rows(engine, source.tenant_id, "main", user_id=source.user_id,
                                             _predicate="commitment_state")
             if r.get("user_id") == source.user_id and r["predicate"] == "commitment_state"}
    for change in changes:
        span = change["span"]
        original = change.get("identity_span", span)
        key = ["commitment-state-v1", source.tenant_id, source.user_id, source.cid, original.start, change["state"]]
        identifier = str(uuid5(NAMESPACE_URL, json.dumps(key)))
        prior = by_id.get(identifier)
        if prior is not None:
            previous = by_id.get(prior.get("calibration", {}).get("previous_assertion_id"))
            # A retry completes an interrupted state-write/cancel sequence.
            cancel_predecessor(previous, identifier)
            report["assertion_ids"].append(identifier)
            if prior.get("calibration", {}).get("intention_id"):
                report["intention_ids"].append(prior["calibration"]["intention_id"])
            continue
        candidates = [row for row in by_id.values() if row.get("user_id") == source.user_id
                      and row.get("branch", "main") == "main" and row["status"] == "active"
                      and row["predicate"] == "commitment_state"
                      and row.get("calibration", {}).get("commitment_state") == "pending"
                      and _action_key(row.get("calibration", {}).get("action", "")) == change["action_key"]
                      and (parse_dt(row.get("valid_from")) or said_at) <= said_at
                      and _commitment_readable(engine, source, row)]
        is_change = change["state"] != "pending"
        selector = change["previous_event_time"] if change["state"] == "rescheduled" else change["event_time"]
        if is_change and len(candidates) > 1 and selector and selector.get("date"):
            candidates = [row for row in candidates if row["calibration"].get("event_time", {}).get("date") == selector["date"]]
        if is_change and not candidates and change["state"] == "completed":
            continue  # An ordinary past-tense fact does not invent a prior commitment.
        if is_change and len(candidates) != 1:
            report["unresolved"].append({"source_span": span.to_dict(), "reason": "ambiguous_commitment_target" if candidates else "missing_commitment_target", "action": change["action"]})
            continue
        previous = candidates[0] if is_change else None
        commitment_id = previous["scope"]["commitment_id"] if previous else hashlib.sha256(identifier.encode()).hexdigest()[:24]
        state = "pending" if change["state"] == "rescheduled" else change["state"]
        temporal = change["event_time"]
        intention_id = None
        if state == "pending" and temporal["status"] == "resolved":
            intention_id = str(uuid5(NAMESPACE_URL, "commitment-intention-v1:" + identifier))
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
        touched = [identifier] + [rid for rid, row in by_id.items() if row.get("scope", {}).get("commitment_id") == commitment_id]
        by_id.update((r["id"], r) for r in _scoped_rows(engine, source.tenant_id, "main", ids=touched)
                     if r["id"] in touched and r.get("user_id") == source.user_id and r["predicate"] == "commitment_state")
        report["created_count"] += 1
        report["assertion_ids"].append(identifier)
        cancel_predecessor(previous, identifier)
    return report
